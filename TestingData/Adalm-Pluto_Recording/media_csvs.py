# -*- coding: utf-8 -*-
"""Junta os CSVs do sweep de threshold (threshold,pacotes) num so, com a media.

Cada CSV e o resultado do sweep de um ficheiro .bin.
Para cada threshold faz-se a media dos valores de todos os CSVs que tenham
esse threshold.
"""

import glob
import os
import re
import sys

import matplotlib
# Tem de ser chamado antes de importar o pyplot (evita o UserWarning do backend)
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import numpy as np

# ==============================================================================
# CONFIGURACAO
# ==============================================================================
# Pasta onde estao os CSV do sweep.
# Por omissao e a pasta "Results" ao lado deste script, por isso funciona
# independentemente da pasta de onde se corre o python.
PASTA_CSV = os.path.join(os.path.dirname(os.path.abspath(__file__)), "Results\ThresholdPack\FEUPParkingLot_3_dez_2026")

# Tambem se pode indicar a pasta como argumento:
#   python3 media_csvs.py /caminho/para/Results
if len(sys.argv) > 1:
    PASTA_CSV = sys.argv[1]

# Nomes aceites: resultado_pacotes_<nome>.csv (formato do sweep) e
# resultado_wifi_<nome>.csv (ficheiros que ja existem na pasta Results).
PADROES_CSV = ["resultado_pacotes_*.csv", "resultado_*.csv"]


def ler_csv(caminho):
    """Le um CSV com o formato 'threshold,pacotes' e devolve duas listas."""
    thresholds = []
    pacotes = []

    with open(caminho, "r") as f:
        for linha in f:
            linha = linha.strip()
            if not linha:
                continue
            # Salta o cabecalho (threshold,pacotes)
            if linha.lower().startswith("threshold"):
                continue

            partes = linha.split(",")
            if len(partes) < 2:
                continue

            try:
                th = float(partes[0])
                p = float(partes[1])
            except ValueError:
                # Linha que nao e um par numero,numero
                continue

            thresholds.append(th)
            pacotes.append(p)

    return thresholds, pacotes


# ==============================================================================
# LER TODOS OS CSV
# ==============================================================================
if not os.path.isdir(PASTA_CSV):
    raise SystemExit("Pasta nao encontrada: {}".format(PASTA_CSV))

caminhos = []
vistos = set()
for padrao in PADROES_CSV:
    for c in sorted(glob.glob(os.path.join(PASTA_CSV, padrao))):
        real = os.path.abspath(c)
        if real in vistos:
            continue
        # Ignora ficheiros que ja sejam medias de execucoes anteriores
        if os.path.basename(c).endswith("_average.csv"):
            continue
        vistos.add(real)
        caminhos.append(c)

if not caminhos:
    raise SystemExit(
        "Nenhum CSV encontrado em: {} (procurei {})".format(
            PASTA_CSV, " e ".join(PADROES_CSV)
        )
    )

# Determinar o nome base sem prefixos 'resultado...' nem sufixo '_<numero>'
# Ex: "resultado_wifi_FEUPLibrary_3_dez_2026_1" -> "FEUPLibrary_3_dez_2026"
primeiro_nome = os.path.splitext(os.path.basename(caminhos[0]))[0]
nome_sem_prefixo = re.sub(r'^(?:resultados?[_-](?:pacotes[_-]|wifi[_-])?)', '', primeiro_nome, flags=re.IGNORECASE)
nome_base = re.sub(r'_\d+$', '', nome_sem_prefixo) or re.sub(r'_\d+$', '', primeiro_nome)

FICHEIRO_SAIDA = os.path.join(PASTA_CSV, "{}_average.csv".format(nome_base))
GRAFICO_SAIDA = os.path.join(PASTA_CSV, "grafico_{}_average.png".format(nome_base))

print("Pasta: {}".format(PASTA_CSV))
print("CSVs encontrados: {}".format(len(caminhos)))
for c in caminhos:
    print("  - {}".format(os.path.basename(c)))

# thresholds[th] -> lista de valores (um por ficheiro)
valores = {}

for caminho in caminhos:
    thresholds, pacotes = ler_csv(caminho)
    print("  {}: {} pontos".format(os.path.basename(caminho), len(thresholds)))

    for th, p in zip(thresholds, pacotes):
        # Arredonda a chave para casar valores iguais vindos de ficheiros diferentes
        chave = round(th, 4)
        valores.setdefault(chave, []).append(p)

# ==============================================================================
# MEDIA POR THRESHOLD
# ==============================================================================
thresholds_media = []
medias = []
desvios = []
n_ficheiros = []

for th in sorted(valores.keys()):
    v = np.array(valores[th], dtype=float)
    thresholds_media.append(th)
    medias.append(v.mean())
    desvios.append(v.std())
    n_ficheiros.append(len(v))

thresholds_media = np.array(thresholds_media)
medias = np.array(medias)
desvios = np.array(desvios)
n_ficheiros = np.array(n_ficheiros)

# ==============================================================================
# GUARDAR CSV
# ==============================================================================
out = np.column_stack((thresholds_media, medias, desvios, n_ficheiros))
np.savetxt(
    FICHEIRO_SAIDA,
    out,
    delimiter=",",
    header="threshold,pacotes_medio,desvio_padrao,n_ficheiros",
    comments="",
    fmt=["%.4f", "%.4f", "%.4f", "%d"],
)
print("CSV guardado em: {}".format(FICHEIRO_SAIDA))

# ==============================================================================
# PLOTAR E GUARDAR PNG
# ==============================================================================
fig, ax = plt.subplots(figsize=(9, 5))

ax.errorbar(
    thresholds_media,
    medias,
    yerr=desvios,
    fmt="-o",
    linewidth=2,
    capsize=4,
    elinewidth=1.2,
    label="Mean tags (±1 std dev)",
)

ax.set_xlabel("Threshold")
ax.set_ylabel("Tags")
ax.set_title("Mean Tags vs. Threshold ({})".format(nome_base))
ax.grid(True, linestyle="--", alpha=0.5)
ax.legend()

fig.tight_layout()
fig.savefig(GRAFICO_SAIDA, dpi=300)
plt.close(fig)
print("Grafico guardado em: {}".format(GRAFICO_SAIDA))