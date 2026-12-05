# -*- coding: utf-8 -*-

import sys
# Adiciona a pasta onde está o top_block.py ao caminho do Python
sys.path.append("/mnt/c/Users/josed/Universidade/ComDig")

import glob
import os
import time
import matplotlib
# Tem de ser chamado antes de importar o pyplot (evita o UserWarning do backend)
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import numpy as np
import pmt
from gnuradio import gr
from top_block import top_block  # ficheiro gerado pelo GRC (No GUI)

# ==============================================================================
# CONFIGURAÇÃO DE PASTAS E THRESHOLDS
# ==============================================================================
PASTA_ENTRADA = "/mnt/c/Users/josed/Universidade/ComDig/TestingData/Adalm-Pluto_Recording/To test"
PASTA_SAIDA = "/mnt/c/Users/josed/Universidade/ComDig/TestingData/Adalm-Pluto_Recording/Results"

thresholds = np.linspace(0.2, 0.9, 80)

# Criar a pasta de saída caso não exista
if not os.path.exists(PASTA_SAIDA):
    os.makedirs(PASTA_SAIDA)


class PacketCounter(gr.basic_block):
    """Conta os pacotes (PDUs) que saem do último bloco da cadeia.

    Ligado ao porto de mensagens 'out' do ofdm_decode_mac, conta uma
    unidade por cada tramo MAC descodificado com sucesso.
    """

    def __init__(self):
        gr.basic_block.__init__(
            self, name="packet_counter", in_sig=None, out_sig=None
        )
        self.n_pacotes = 0
        self.message_port_register_in(pmt.intern("in"))
        self.set_msg_handler(pmt.intern("in"), self.handle_msg)

    def handle_msg(self, msg):
        # Cada mensagem recebida neste porto corresponde a um pacote
        self.n_pacotes += 1

    def work(self, input_items, output_items):
        # Bloco só de mensagens: não tem fluxo de amostras
        return 0


def formatar_tempo(segundos):
    """Converte segundos para um formato legível (MM:SS ou HH:MM:SS)."""
    m, s = divmod(int(segundos), 60)
    h, m = divmod(m, 60)
    if h > 0:
        return "{:02d}h {:02d}m {:02d}s".format(h, m, s)
    return "{:02d}m {:02d}s".format(m, s)


# procurar todos os ficheiros .bin na pasta especificada
padrao_ficheiros = os.path.join(PASTA_ENTRADA, "*.bin")
ficheiros_bin = sorted(glob.glob(padrao_ficheiros))

if not ficheiros_bin:
    print("Nenhum ficheiro .bin encontrado em: {}".format(PASTA_ENTRADA))
else:
    total_ficheiros = len(ficheiros_bin)
    total_iteracoes_por_ficheiro = len(thresholds)
    total_passos_globais = total_ficheiros * total_iteracoes_por_ficheiro

    print("Encontrados {} ficheiros para processar.".format(total_ficheiros))
    print("Total de iterações por ficheiro: {}".format(total_iteracoes_por_ficheiro))
    print("Total global de testes: {}\n".format(total_passos_globais))

tempo_inicio_global = time.time()
passos_concluidos = 0

for idx_f, caminho_ficheiro in enumerate(ficheiros_bin):
    nome_base = os.path.splitext(os.path.basename(caminho_ficheiro))[0]

    print(
        "[{}/{}] Processando ficheiro: {}".format(
            idx_f + 1, total_ficheiros, os.path.basename(caminho_ficheiro)
        )
    )

    pacotes = []

    for i, th in enumerate(thresholds):
        tb = top_block(threshold=float(th), file_path=caminho_ficheiro)

        contador = PacketCounter()
        tb.msg_connect((tb.ieee802_11_ofdm_decode_mac_0, 'out'), (contador, 'in'))

        # Calar o "MESSAGE DEBUG PRINT" do top_block: durante o sweep só queremos
        # a linha de progresso de cada iteração no terminal.
        tb.msg_disconnect(
            (tb.ieee802_11_ofdm_decode_mac_0, 'out'),
            (tb.blocks_message_debug_0, 'print'),
        )

        t0 = time.time()
        tb.start()
        tb.wait()
        # Pequena pausa para o último PDU ser entregue ao contador antes de parar
        time.sleep(0.2)
        dt = time.time() - t0

        pacotes.append(contador.n_pacotes)

        # Atualização do progresso e estimativa de tempo
        passos_concluidos += 1
        tempo_decorrido = time.time() - tempo_inicio_global
        tempo_medio_por_passo = tempo_decorrido / passos_concluidos

        passos_restantes = total_passos_globais - passos_concluidos
        eta_segundos = passos_restantes * tempo_medio_por_passo

        print(
            "  [{:2d}/{}] th={:.2f} | pacotes={:4d} ({:.1f}s) | ETA total: {}".format(
                i + 1,
                total_iteracoes_por_ficheiro,
                th,
                contador.n_pacotes,
                dt,
                formatar_tempo(eta_segundos)
            )
        )

        tb.stop()
        del tb, contador

    # Guardar CSV
    resultado = np.column_stack((thresholds, pacotes))
    nome_csv = os.path.join(PASTA_SAIDA, "resultado_pacotes_{}.csv".format(nome_base))
    nome_png = os.path.join(PASTA_SAIDA, "grafico_pacotes_{}.png".format(nome_base))

    np.savetxt(
        nome_csv,
        resultado,
        delimiter=",",
        header="threshold,pacotes",
        comments="",
    )

    # Guardar Gráfico
    plt.figure()
    plt.plot(thresholds, pacotes, "b-o")
    plt.title("Ficheiro: {}".format(nome_base))
    plt.xlabel("Threshold")
    plt.ylabel("Número de pacotes (saída do último bloco)")
    plt.grid(True)
    plt.savefig(nome_png)
    plt.close()

    print("\nGuardado: {}".format(nome_csv))
    print("Guardado: {}\n".format(nome_png))

tempo_total = time.time() - tempo_inicio_global
print("Processamento concluído para todos os ficheiros em {}.".format(formatar_tempo(tempo_total)))
