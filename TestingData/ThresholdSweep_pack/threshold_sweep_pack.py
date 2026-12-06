# -*- coding: utf-8 -*-
"""Sweep do threshold do OFDM Sync Short vs pacotes que saem do OFDM Decode MAC.

Compativel com Python 2.7 (e tambem com Python 3).

O que faz, por cada ficheiro .bin:
  - varia o threshold do ieee802_11_ofdm_sync_short
  - corre a cadeia completa (top_block gerado pelo GRC)
  - conta os PDUs que saem do ieee802_11_ofdm_decode_mac
  - guarda resultado_pacotes_<nome>.csv  (threshold,pacotes)
  - guarda grafico_pacotes_<nome>.png

Porque e que a versao anterior ficava "em sleep" no htop:
  1) os .bin estao em /mnt/c (disco do Windows visto pelo WSL). Ler 500 MB
     vezes 80 thresholds vezes N ficheiros, com varios processos em paralelo,
     poe o disco a fazer thrashing: os processos ficam bloqueados no read()
     e o htop mostra-os a dormir. Aqui cada ficheiro e copiado UMA vez para
     /dev/shm (RAM) e todas as passagens leem de la.
  2) tb.wait() ficava a espera para sempre quando o flowgraph nao terminava.
     Aqui ha deteccao de estagnacao: se a posicao do ficheiro e o contador de
     pacotes pararem, o flowgraph e parado e o teste e marcado (-1).
  3) o flowgraph antigo nunca era libertado (del tb sem stop/wait), por isso
     os threads acumulavam ao longo das iteracoes.

Uso:
  python2 threshold_sweep_pack.py
  python2 threshold_sweep_pack.py --pontos 40 --th-min 0.2 --th-max 0.9
  python2 threshold_sweep_pack.py -j 2 --no-cache
"""

from __future__ import print_function

import argparse
import glob
import multiprocessing as mp
import os
import sys
import threading
import time
import traceback

# ==============================================================================
# CONFIGURACAO
# ==============================================================================
# Pasta onde esta o top_block.py gerado pelo GRC (pode ser mudada com COMDIG_DIR)
PASTA_TOP_BLOCK = os.environ.get("COMDIG_DIR", "/mnt/c/Users/josed/Universidade/ComDig")
if PASTA_TOP_BLOCK not in sys.path:
    sys.path.append(PASTA_TOP_BLOCK)

import numpy as np
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pmt
from gnuradio import gr, blocks
import ieee802_11
from top_block import top_block  # ficheiro gerado pelo GRC (No GUI)

BASE = os.path.dirname(os.path.abspath(__file__))
PASTA_ENTRADA = os.path.join(BASE, "..", "Adalm-Pluto_Recording", "To test")
PASTA_SAIDA = os.path.join(BASE, "..", "Adalm-Pluto_Recording", "Results")

# Limites do sweep. 80 pontos de 0.2 a 0.9 e o que ja estava a ser usado.
TH_MIN = 0.2
TH_MAX = 0.9
PONTOS = 80

# Flowgraphs em paralelo. 1 e o mais seguro e, com os ficheiros em RAM,
# raramente compensa subir: cada flowgraph ja usa varios threads por bloco.
N_PROCESSOS = 1

# Rede de seguranca: se nada mexer durante LIMITE_PARADO segundos
# (posicao do ficheiro e pacotes parados), o teste e parado.
LIMITE_PARADO = 120
# Teto absoluto por teste, mesmo que va progredindo.
TIMEOUT_TESTE = 30 * 60

# De quanto em quanto tempo sai uma linha de heartbeat (modo sequencial).
INTERVALO_HEARTBEAT = 10
# Se o tb.start() nao voltar neste tempo, o teste e dado como falhado.
LIMITE_ARRANQUE = 120

# Ficheiro todo lido e contagem parada: e o fim normal do teste. So se espera
# este tempo pelos ultimos PDUs que ainda estejam nos buffers.
LIMITE_DRENAGEM = 5

# Numero de amostras que o sync_short copia por cada deteccao (2. argumento
# do ofdm_sync_short nesta versao do gr-ieee802-11). O top_block passa 5200,
# ou seja ~65 simbolos OFDM: uma trama de 1500 bytes so cabe se for de ritmo
# alto. Beacons e tramas de gestao a 6 Mbit/s (~250 bytes, ~85 simbolos) sao
# cortadas e o decode_mac nunca as descodifica. 540*80 = 43200 e o valor de
# referencia do gr-ieee802-11. 0 = nao mexer (fica o do top_block).
MAX_SAMPLES_SYNC_SHORT = 43200


# ==============================================================================
# BLOCOS AUXILIARES
# ==============================================================================
class PacketCounter(gr.basic_block):
    """Conta os PDUs que saem do ofdm_decode_mac (1 por trama MAC descodificada)."""

    def __init__(self):
        gr.basic_block.__init__(self, name="packet_counter", in_sig=None, out_sig=None)
        self.n_pacotes = 0
        self.message_port_register_in(pmt.intern("in"))
        self.set_msg_handler(pmt.intern("in"), self.handle_msg)

    def handle_msg(self, msg):
        self.n_pacotes += 1

    def work(self, input_items, output_items):
        return 0


class SyncShortCounter(gr.sync_block):
    """Conta as deteccoes (tags) a saida do sync short. Usado pelo debug_um_teste.py."""

    def __init__(self, keys=("ofdm_start", "wifi_start")):
        gr.sync_block.__init__(self, name="sync_short_counter",
                               in_sig=[np.complex64], out_sig=None)
        self.keys = keys
        self.n_deteccoes = 0

    def work(self, input_items, output_items):
        n = len(input_items[0])
        for t in self.get_tags_in_window(0, 0, n):
            if pmt.symbol_to_string(t.key) in self.keys:
                self.n_deteccoes += 1
        return n


# ==============================================================================
# UTILITARIOS
# ==============================================================================
def formatar_tempo(segundos):
    m, s = divmod(int(segundos), 60)
    h, m = divmod(m, 60)
    if h > 0:
        return "{:02d}h {:02d}m {:02d}s".format(h, m, s)
    return "{:02d}m {:02d}s".format(m, s)


def _bloco(tb, preferido, fragmento):
    """Devolve o bloco do top_block, aceitando nomes diferentes do habitual."""
    try:
        b = getattr(tb, preferido, None)
    except Exception:
        b = None
    if b is not None and hasattr(b, "to_basic_block"):
        return b
    for nome in dir(tb):
        if fragmento in nome:
            try:
                v = getattr(tb, nome)
            except Exception:
                continue
            if hasattr(v, "to_basic_block"):
                return v
    return None


def _encontrar_sync_short(tb):
    return _bloco(tb, "ieee802_11_ofdm_sync_short_0", "sync_short")


def _posicao(caminho_real):
    """Posicao de leitura do ficheiro, via /proc (Linux/WSL). None se indisponivel."""
    try:
        fds = os.listdir("/proc/self/fd")
    except OSError:
        return None
    for fd in fds:
        try:
            if os.path.realpath("/proc/self/fd/" + fd) != caminho_real:
                continue
            f = open("/proc/self/fdinfo/" + fd, "r")
            try:
                for linha in f:
                    if linha.startswith("pos:"):
                        return int(linha.split()[1])
            finally:
                f.close()
        except (OSError, IOError, ValueError):
            continue
    return None


# ------------------------------------------------------------------------------
# Cache: copia cada .bin para RAM (/dev/shm) uma unica vez
# ------------------------------------------------------------------------------
def escolher_cache():
    for cand in ("/dev/shm", "/tmp"):
        if not (os.path.isdir(cand) and os.access(cand, os.W_OK)):
            continue
        p = os.path.join(cand, "comdig_sweep")
        try:
            if not os.path.isdir(p):
                os.makedirs(p)
            return p
        except OSError:
            continue
    return None


# shutil.copyfile le em blocos de 16 KB: em /mnt/c (WSL) isso e lentissimo.
# Blocos grandes + progresso para se ver que esta a andar.
BLOCO_COPIA = 8 * 1024 * 1024


def _copiar(caminho, alvo, tamanho):
    """Copia com blocos grandes, mostrando progresso a cada segundo."""
    lido = 0
    t0 = time.time()
    ultimo_aviso = t0
    origem = open(caminho, "rb")
    destino = open(alvo, "wb")
    try:
        while True:
            bloco = origem.read(BLOCO_COPIA)
            if not bloco:
                break
            destino.write(bloco)
            lido += len(bloco)
            agora = time.time()
            if agora - ultimo_aviso >= 1.0:
                ultimo_aviso = agora
                decorrido = max(1e-6, agora - t0)
                velocidade = lido / decorrido
                falta = max(0.0, (tamanho - lido) / max(1.0, velocidade))
                print("  copia {:5.1f}%  {:.0f}/{:.0f} MB  {:.0f} MB/s  falta {}"
                      .format(100.0 * lido / max(1, tamanho), lido / 1048576.0,
                              tamanho / 1048576.0, velocidade / 1048576.0,
                              formatar_tempo(falta)))
                sys.stdout.flush()
    finally:
        origem.close()
        destino.close()


def preparar_ficheiro(caminho, cache):
    """Devolve o caminho a usar no flowgraph (copia em cache, se valer a pena)."""
    if cache is None:
        return caminho

    tamanho = os.path.getsize(caminho)
    alvo = os.path.join(cache, os.path.basename(caminho))

    try:
        if (os.path.isfile(alvo) and os.path.getsize(alvo) == tamanho
                and os.path.getmtime(alvo) >= os.path.getmtime(caminho)):
            print("  ja em cache: {} ({:.0f} MB)".format(
                os.path.basename(alvo), tamanho / 1048576.0))
            sys.stdout.flush()
            return alvo
    except OSError:
        pass

    try:
        st = os.statvfs(cache)
        livre = st.f_bavail * st.f_frsize
    except OSError:
        livre = 0
    if livre < tamanho + 64 * 1024 * 1024:
        print("  (sem espaco em {} para copiar {} GB; a ler no sitio)"
              .format(cache, round(tamanho / 1e9, 2)))
        return caminho

    t0 = time.time()
    print("  a copiar para RAM: {} ({:.0f} MB)...".format(
        os.path.basename(caminho), tamanho / 1048576.0))
    sys.stdout.flush()
    _copiar(caminho, alvo, tamanho)
    if os.path.getsize(alvo) != tamanho:
        print("  AVISO: copia incompleta ({} de {} bytes); a ler no sitio"
              .format(os.path.getsize(alvo), tamanho))
        return caminho
    print("  copia feita em {} -> {}".format(formatar_tempo(time.time() - t0), alvo))
    sys.stdout.flush()
    return alvo


# ------------------------------------------------------------------------------
# Correr um flowgraph com deteccao de estagnacao
# ------------------------------------------------------------------------------
_PATCH_DEBUG = [False]
_PATCH_SOCKET = [False]
_PATCH_SYNC = [False]
_SYNC_MAX = [None]


class SorvedouroNulo(gr.basic_block):
    """Substitui o blocks.message_debug: aceita PDUs e nao imprime nada.

    E um bloco GNU Radio a serio (deriva de gr.basic_block), por isso o
    msg_connect do top_block funciona normalmente; so o handler e que descarta
    a mensagem em vez de a formatar e escrever no terminal.
    """

    def __init__(self, *args, **kwargs):
        gr.basic_block.__init__(self, name="sorvedouro_nulo", in_sig=None, out_sig=None)
        self.message_port_register_in(pmt.intern("print"))
        self.set_msg_handler(pmt.intern("print"), self.handle_msg)

    def handle_msg(self, msg):
        pass

    def work(self, input_items, output_items):
        return 0


class SorvedouroPDU(gr.basic_block):
    """Substitui o blocks.socket_pdu (UDP_SERVER) do grafo do GRC.

    O servidor UDP do socket_pdu fica bloqueado a espera de um cliente e a sua
    thread nunca termina: e por isso que o tb.wait() nao voltava e o processo
    parecia congelado depois de ler o ficheiro todo. O sweep nao usa a saida
    UDP, por isso o bloco passa a ser um sorvedouro que descarta os PDUs.
    """

    def __init__(self, *args, **kwargs):
        gr.basic_block.__init__(self, name="sorvedouro_pdu", in_sig=None, out_sig=None)
        self.message_port_register_in(pmt.intern("pdus"))
        self.set_msg_handler(pmt.intern("pdus"), self.handle_msg)

    def handle_msg(self, msg):
        pass

    def work(self, input_items, output_items):
        return 0


class SaidaSilenciosa(object):
    """Silencia o stdout do processo durante o flowgraph.

    O message_debug nao era o unico a escrever: os blocos ieee802_11 (ex.:
    ofdm_parse_mac) fazem print de cada trama. Isto redirecciona o descritor 1
    (e o sys.stdout) para /dev/null enquanto o grafo corre, apanhando tambem
    prints feitos em C/C++. O stderr fica intacto.
    """

    def __init__(self):
        self._fd_original = None
        self._devnull = None

    def entrar(self):
        try:
            sys.stdout.flush()
        except Exception:
            pass
        self._fd_original = os.dup(1)
        self._devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(self._devnull, 1)

    def escrever(self, texto):
        """Escreve no terminal mesmo com o stdout silenciado (heartbeat)."""
        if self._fd_original is None:
            try:
                sys.stdout.write(texto)
                sys.stdout.flush()
            except Exception:
                pass
            return
        try:
            os.write(self._fd_original, texto)
        except Exception:
            pass

    def sair(self):
        try:
            sys.stdout.flush()
        except Exception:
            pass
        if self._devnull is not None:
            os.close(self._devnull)
            self._devnull = None
        if self._fd_original is not None:
            os.dup2(self._fd_original, 1)
            os.close(self._fd_original)
            self._fd_original = None


def _instalar_patch_debug():
    """Garante que o top_block nao imprime PDUs: message_debug vira sorvedouro.

    Feito antes de construir o top_block, para que a ligacao do GRC
    (decode_mac -> message_debug) apanhe logo a versao silenciosa.
    """
    if _PATCH_DEBUG[0]:
        return
    blocks.message_debug = SorvedouroNulo
    _PATCH_DEBUG[0] = True


def _instalar_patch_socket_pdu():
    """Troca o socket_pdu (servidor UDP) por um sorvedouro sem thread."""
    if _PATCH_SOCKET[0]:
        return
    blocks.socket_pdu = SorvedouroPDU
    _PATCH_SOCKET[0] = True


def _instalar_patch_sync_short(max_samples):
    """Troca o max_samples (2. argumento) do ofdm_sync_short, em runtime.

    Feito antes de construir o top_block, para nao ser preciso editar o
    ficheiro gerado pelo GRC. Se max_samples for 0/None nao se mexe.
    """
    _SYNC_MAX[0] = int(max_samples) if max_samples else None
    if _PATCH_SYNC[0] or _SYNC_MAX[0] is None:
        return
    try:
        original = ieee802_11.ofdm_sync_short
    except Exception:
        return

    def _sync_short(th, *rest):
        m = _SYNC_MAX[0]
        if m and len(rest) >= 1:
            return original(th, m, *rest[1:])
        return original(th, *rest)

    ieee802_11.ofdm_sync_short = _sync_short
    _PATCH_SYNC[0] = True


def _parar(tb, limite=15.0):
    """tb.stop() pode bloquear para sempre; corre numa thread com limite."""
    def _stop():
        try:
            tb.stop()
        except Exception:
            pass

    h = threading.Thread(target=_stop)
    h.daemon = True
    h.start()
    h.join(limite)
    return not h.is_alive()


def _arrancar(tb, limite):
    """Arranca o grafo numa thread; nao aceita ficar preso em tb.start()."""
    caixa = {"erro": None, "voltou": False}

    def _start():
        try:
            tb.start()
            caixa["voltou"] = True
        except Exception as e:  # noqa: BLE001 - devolvido ao chamador
            caixa["erro"] = traceback.format_exc()

    h = threading.Thread(target=_start)
    h.daemon = True
    h.start()
    h.join(limite)
    if h.is_alive():
        raise RuntimeError("tb.start() nao voltou em {:.0f}s".format(limite))
    if caixa["erro"] is not None:
        raise RuntimeError(caixa["erro"])


def _arrancar_vigia(silencio, estado, contador, th, parar):
    """Thread que escreve o estado a cada INTERVALO_HEARTBEAT segundos.

    E independente do fluxo principal: se o top_block ou o tb.start()
    bloquear, as linhas continuam a sair e dizem em que passo ficou.
    """
    def _vigia():
        t0 = time.time()
        while not parar.wait(INTERVALO_HEARTBEAT):
            try:
                cpu = os.times()[0] + os.times()[1]
                linha = "      [th={:.3f}] {:>4.0f}s | cpu {:.0f}s | {}".format(
                    float(th), time.time() - t0, cpu, estado["estagio"])
                pos = estado.get("pos")
                tam = estado.get("tamanho")
                if pos is not None and tam:
                    linha += " | ficheiro {:.0f}/{:.0f} MB".format(
                        pos / 1048576.0, tam / 1048576.0)
                linha += " | pacotes {}\n".format(contador.n_pacotes)
                silencio.escrever(linha)
            except Exception:
                pass

    vigia = threading.Thread(target=_vigia)
    vigia.daemon = True
    vigia.start()
    return vigia


def executar(caminho_exec, th, progresso=False):
    """Corre o flowgraph uma vez. Devolve (n_pacotes, segundos, parado, erro).

    progresso=True (só no modo sequencial) escreve um heartbeat a cada
    INTERVALO_HEARTBEAT segundos, para se ver se o grafo está a andar ou preso.
    """
    tb = None
    contador = PacketCounter()
    silencio = SaidaSilenciosa()
    vigia_parar = threading.Event()
    estado = {"estagio": "inicio", "pos": None, "tamanho": 0}
    try:
        # Antes de construir o grafo: nada de prints do message_debug e um
        # socket_pdu sem thread (senao o tb.wait() pode nunca voltar).
        _instalar_patch_socket_pdu()
        _instalar_patch_debug()
        _instalar_patch_sync_short(_SYNC_MAX[0])
        # E nada do grafo (Python ou C) chega ao terminal enquanto corre.
        silencio.entrar()
        estado["estagio"] = "a construir o top_block"
        if progresso:
            _arrancar_vigia(silencio, estado, contador, th, vigia_parar)
        tb = top_block(threshold=float(th), file_path=caminho_exec)

        estado["estagio"] = "a procurar o bloco decode_mac"
        dec = _bloco(tb, "ieee802_11_ofdm_decode_mac_0", "decode_mac")
        if dec is None:
            raise RuntimeError("bloco ofdm_decode_mac nao encontrado no top_block")

        tb.msg_connect((dec, "out"), (contador, "in"))

        # Redundancia: o patch acima ja garante que nenhum message_debug
        # imprime; isto desliga tambem a ligacao, caso o grafo use outro nome.
        dbg = getattr(tb, "blocks_message_debug_0", None)
        if dbg is not None:
            try:
                tb.msg_disconnect((dec, "out"), (dbg, "print"))
            except Exception:
                pass

        # O ofdm_parse_mac do grafo so serve de depuracao: imprime cada trama
        # e nao alimenta mais nada. Desligado poupa CPU (e ruido).
        parse_mac = getattr(tb, "ieee802_11_ofdm_parse_mac_0", None)
        if parse_mac is None:
            parse_mac = _bloco(tb, "ieee802_11_ofdm_parse_mac_0", "parse_mac")
        if parse_mac is not None:
            try:
                tb.msg_disconnect((dec, "out"), (parse_mac, "in"))
            except Exception:
                pass

        caminho_real = os.path.realpath(caminho_exec)
        try:
            tamanho = os.path.getsize(caminho_exec)
        except OSError:
            tamanho = 0

        fim = threading.Event()

        def _esperar():
            try:
                tb.wait()
            except Exception:
                pass
            fim.set()

        estado["tamanho"] = tamanho
        estado["estagio"] = "a arrancar o grafo (tb.start)"
        t0 = time.time()
        _arrancar(tb, LIMITE_ARRANQUE)
        estado["estagio"] = "a correr"
        espera = threading.Thread(target=_esperar)
        espera.daemon = True
        espera.start()

        ultimo = time.time()
        ultima_marca = None
        parado = False

        while True:
            if fim.wait(0.5):
                break
            pos = _posicao(caminho_real)
            marca = (contador.n_pacotes, pos)
            agora = time.time()
            if marca != ultima_marca:
                ultima_marca = marca
                ultimo = agora

            lido_tudo = (pos is not None and tamanho and pos >= tamanho)
            sem_mexer = agora - ultimo
            decorrido = agora - t0

            estado["pos"] = pos
            if lido_tudo:
                estado["estagio"] = "a correr (ficheiro todo lido, a drenar)"
            elif sem_mexer > 5.0:
                estado["estagio"] = "SEM PROGRESSO ha {:.0f}s".format(sem_mexer)
            else:
                estado["estagio"] = "a correr"

            # Ficheiro todo lido e contagem parada: o teste acabou. O grafo
            # pode nao terminar sozinho (blocos que ficam a espera), por isso
            # isto e um fim normal, nao uma estagnacao.
            if lido_tudo and sem_mexer > LIMITE_DRENAGEM:
                estado["estagio"] = "fim (ficheiro lido, grafo parado)"
                _parar(tb)
                fim.wait(5.0)
                break
            if sem_mexer > LIMITE_PARADO or decorrido > TIMEOUT_TESTE:
                parado = True
                estado["estagio"] = "a parar (estagnado ha {:.0f}s)".format(sem_mexer)
                _parar(tb)
                fim.wait(10.0)
                break

        dt = time.time() - t0
        espera.join(5.0)
        time.sleep(0.2)  # deixa o ultimo PDU chegar ao contador
        _parar(tb)
        return (contador.n_pacotes, dt, parado, None)
    except Exception:
        return (-1, 0.0, False, traceback.format_exc())
    finally:
        vigia_parar.set()
        if tb is not None:
            _parar(tb, 5.0)
            # Nao usar "del tb": em Python 2 e SyntaxError, porque o nome e
            # referido pela funcao _esperar (espaco envolvente aninhado).
            tb = None
        # Devolver o terminal (corre sempre, mesmo com Ctrl-C).
        silencio.sair()


def _tarefa(args):
    """Wrapper para o Pool (o Pool exige uma funcao de topo)."""
    caminho_exec, th = args
    return executar(caminho_exec, th)


# ==============================================================================
# SWEEP DE UM FICHEIRO
# ==============================================================================
def sweep_ficheiro(caminho, thresholds, pool, cache):
    caminho_exec = preparar_ficheiro(caminho, cache)

    tarefas = [(caminho_exec, float(th)) for th in thresholds]

    pacotes = [None] * len(thresholds)
    tempos = [0.0] * len(thresholds)
    t_inicio = time.time()

    def _reportar(i, n, dt, parado, erro):
        pacotes[i] = n
        tempos[i] = dt
        feito = i + 1
        decorrido = time.time() - t_inicio
        por_teste = decorrido / max(1, feito)
        eta = por_teste * (len(thresholds) - feito)
        if erro:
            print("  [ERRO] th={:.4f}: {}".format(thresholds[i], erro))
        elif parado:
            print("  [PARADO] th={:.4f}: estagnou; contagem incompleta ({})"
                  .format(thresholds[i], n))
        print("  [{:3d}/{}] th={:.4f} | pacotes={:6d} | {:.1f}s | ETA {}"
              .format(feito, len(thresholds), thresholds[i], n, dt,
                      formatar_tempo(eta)))
        sys.stdout.flush()

    if pool is None:
        for i, tarefa in enumerate(tarefas):
            # Dizer ja qual e o teste a correr (o resultado so sai no fim).
            print("  [{:3d}/{}] th={:.4f} -> a correr...".format(
                i + 1, len(thresholds), thresholds[i]))
            sys.stdout.flush()
            n, dt, parado, erro = executar(tarefa[0], tarefa[1],
                                           progresso=True)
            _reportar(i, n, dt, parado, erro)
    else:
        # imap devolve por ordem e vai libertando resultados a medida que saem
        for i, (n, dt, parado, erro) in enumerate(pool.imap(_tarefa, tarefas, 1)):
            _reportar(i, n, dt, parado, erro)

    return pacotes, tempos


def guardar_ficheiro(caminho, pasta_saida, thresholds, pacotes, tempos, log=False):
    nome_base = os.path.splitext(os.path.basename(caminho))[0]
    nome_csv = os.path.join(pasta_saida, "resultado_pacotes_{}.csv".format(nome_base))
    nome_png = os.path.join(pasta_saida, "grafico_pacotes_{}.png".format(nome_base))

    np.savetxt(
        nome_csv,
        np.column_stack((thresholds, pacotes, tempos)),
        delimiter=",",
        header="threshold,pacotes,tempo_s",
        comments="",
        fmt=["%.4f", "%d", "%.2f"],
    )

    plt.figure()
    if log:
        plt.semilogy(thresholds, pacotes, "b-o")
    else:
        plt.plot(thresholds, pacotes, "b-o")
    plt.title(u"Ficheiro: {}".format(nome_base.decode("utf-8", "replace")
                                     if isinstance(nome_base, bytes) else nome_base))
    plt.xlabel("Threshold (OFDM Sync Short)")
    plt.ylabel(u"N\u00famero de pacotes (OFDM Decode MAC)")
    plt.grid(True)
    plt.savefig(nome_png)
    plt.close()

    print("Guardado: {}".format(nome_csv))
    print("Guardado: {}".format(nome_png))
    if any(p < 0 for p in pacotes):
        print("AVISO: ha testes com erro/estagnacao (valor -1) neste ficheiro.")
    sys.stdout.flush()


# ==============================================================================
# MAIN
# ==============================================================================
def main(argv=None):
    if argv is None:
        argv = sys.argv[1:]

    p = argparse.ArgumentParser(
        description="Sweep do threshold do OFDM Sync Short vs pacotes do Decode MAC.")
    p.add_argument("--entrada", default=PASTA_ENTRADA, help="pasta com os .bin")
    p.add_argument("--saida", default=PASTA_SAIDA, help="pasta dos CSV/PNG")
    p.add_argument("--th-min", type=float, default=TH_MIN)
    p.add_argument("--th-max", type=float, default=TH_MAX)
    p.add_argument("--pontos", type=int, default=PONTOS)
    p.add_argument("-j", "--processos", type=int, default=N_PROCESSOS)
    p.add_argument("--no-cache", action="store_true",
                   help="nao copiar os .bin para /dev/shm")
    p.add_argument("--max-samples", type=int, default=MAX_SAMPLES_SYNC_SHORT,
                   help="amostras por deteccao no sync_short (43200 = 540 "
                        "simbolos; 5200 = o valor do top_block, so ~65 simbolos; "
                        "0 = nao mexer)")
    p.add_argument("--log", action="store_true", help="eixo Y em escala logaritmica")
    p.add_argument("--so", default=None, help="so ficheiros que contenham este texto")
    args = p.parse_args(argv)

    pasta_saida = os.path.abspath(args.saida)

    if not os.path.isdir(pasta_saida):
        os.makedirs(pasta_saida)

    ficheiros = sorted(glob.glob(os.path.join(args.entrada, "*.bin")))
    if args.so:
        ficheiros = [f for f in ficheiros if args.so in os.path.basename(f)]
    if not ficheiros:
        print("Nenhum ficheiro .bin encontrado em: {}".format(args.entrada))
        return 1

    thresholds = np.linspace(args.th_min, args.th_max, args.pontos)
    cache = None if args.no_cache else escolher_cache()
    _SYNC_MAX[0] = args.max_samples or None

    print("Ficheiros: {} | thresholds: {} | testes: {} | processos: {}".format(
        len(ficheiros), len(thresholds), len(ficheiros) * len(thresholds),
        max(1, args.processos)))
    print("Entrada: {}\nSaida:   {}\nCache:   {}".format(
        args.entrada, pasta_saida, cache or "(desligada)"))
    print("sync_short max_samples: {}\n".format(
        _SYNC_MAX[0] if _SYNC_MAX[0] else "(o do top_block)"))
    sys.stdout.flush()

    # O Pool e criado UMA vez, antes de qualquer flowgraph ter corrido neste
    # processo. Isto e o que evita o bloqueio: fazer fork() depois de o GNU
    # Radio ter lancado threads deixa os filhos presos em locks herdados
    # (aparecem no htop a dormir, para sempre).
    pool = None
    if args.processos > 1:
        pool = mp.Pool(processes=args.processos)

    t_inicio = time.time()
    try:
        for idx, caminho in enumerate(ficheiros):
            print("=" * 70)
            print("[{}/{}] {}".format(idx + 1, len(ficheiros),
                                     os.path.basename(caminho)))
            print("=" * 70)
            sys.stdout.flush()

            pacotes, tempos = sweep_ficheiro(caminho, thresholds, pool, cache)
            guardar_ficheiro(caminho, pasta_saida, thresholds, pacotes, tempos,
                             log=args.log)
            print("")
    finally:
        if pool is not None:
            pool.close()
            pool.join()

    print("Concluido em {}.".format(formatar_tempo(time.time() - t_inicio)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
