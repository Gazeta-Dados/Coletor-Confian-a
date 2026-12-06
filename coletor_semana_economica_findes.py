import os
import re
import csv
import json
import hashlib
import unicodedata
from io import BytesIO
from datetime import datetime
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

try:
    import pdfplumber
    TEM_PDFPLUMBER = True
except ImportError:
    TEM_PDFPLUMBER = False

try:
    from pypdf import PdfReader
    TEM_PYPDF = True
except ImportError:
    TEM_PYPDF = False

# Modos: 'mensal' (últimas semanas/ano atual), 'historico_completo', 'teste_rapido', 'apenas_tabular'
MODO_EXECUCAO = os.getenv("MODO_EXECUCAO", "mensal").strip().lower()
IGNORAR_CHECKPOINT = os.getenv("IGNORAR_CHECKPOINT", "false").lower() == "true"

AGORA = datetime.now()
ANO_ATUAL = AGORA.year
MES_ATUAL = AGORA.month

URL_SEMANA_ECONOMICA = "https://observatoriofindes.com.br/asemanaeconomica/"

PASTA_DADOS = "dados"
os.makedirs(PASTA_DADOS, exist_ok=True)

ARQUIVO_BRUTO = os.path.join(PASTA_DADOS, "semana_economica_bruto.json")
ARQUIVO_EDICOES_JSON = os.path.join(PASTA_DADOS, "semana_economica_edicoes.json")
ARQUIVO_EDICOES_CSV = os.path.join(PASTA_DADOS, "semana_economica_edicoes.csv")
ARQUIVO_TOPICOS_JSON = os.path.join(PASTA_DADOS, "semana_economica_topicos.json")
ARQUIVO_TOPICOS_CSV = os.path.join(PASTA_DADOS, "semana_economica_topicos.csv")

HEADERS_HTTP = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
}

TEMAS_SEMANA_ECONOMICA = [
    ("Atividade Econômica / PIB / IAE", ["pib", "iae-findes", "iae ", "ibc-br", "atividade economica", "produto interno bruto"]),
    ("Indústria e Confiança", ["pim", "producao industrial", "icei", "sondagem industrial", "industria extrativa", "transformacao"]),
    ("Comércio Varejista", ["pmc", "comercio varejista", "varejo", "vendas no varejo"]),
    ("Serviços e Turismo", ["pms", "volume de servicos", "setor de servicos", "turismo"]),
    ("Mercado de Trabalho", ["caged", "pnad", "desemprego", "desocupacao", "emprego formal", "saldo de empregos", "mercado de trabalho"]),
    ("Inflação e Juros", ["ipca", "inpc", "igp-m", "inflacao", "selic", "copom", "taxa de juros", "focus", "boletim focus"]),
    ("Comércio Exterior e Câmbio", ["exportacoes", "importacoes", "balanca comercial", "comercio exterior", "dolar", "cambio"]),
    ("Finanças Públicas e Fiscal", ["arrecadacao", "icms", "resultado primario", "divida publica", "fiscal", "arcabouco"]),
    ("Cenário Internacional", ["eua", "fed", "china", "zona do euro", "fmi", "ocde", "petroleo", "brent", "economia mundial"]),
]


def limpar_texto(txt):
    if txt is None:
        return ""
    return re.sub(r"\s+", " ", str(txt)).strip()


def normalizar_chave(txt):
    sem_acento = "".join(
        c for c in unicodedata.normalize("NFD", str(txt or ""))
        if unicodedata.category(c) != "Mn"
    )
    return re.sub(r"\s+", " ", sem_acento).strip().lower()


def carregar_json(caminho, padrao):
    if os.path.exists(caminho):
        try:
            with open(caminho, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            print(f"   [AVISO] Falha ao ler {caminho}: {e}")
    return padrao


def salvar_json(caminho, dados):
    os.makedirs(os.path.dirname(caminho), exist_ok=True)
    with open(caminho, "w", encoding="utf-8") as f:
        json.dump(dados, f, ensure_ascii=False, indent=2)


def salvar_csv(caminho, registros, colunas_preferenciais=None):
    os.makedirs(os.path.dirname(caminho), exist_ok=True)
    colunas = list(colunas_preferenciais) if colunas_preferenciais else []
    for r in registros:
        for k in r.keys():
            if k not in colunas:
                colunas.append(k)
    if not colunas:
        return
    with open(caminho, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=colunas, delimiter=",", extrasaction="ignore")
        writer.writeheader()
        for r in registros:
            writer.writerow({k: ("" if r.get(k) is None else r.get(k)) for k in colunas})


def extrair_metadados_titulo_semana(titulo, url, ano_fallback=None):
    """
    Interpreta títulos no padrão:
      'Edição 287 | 21.09 a 28.09.2026'
      'Edição 243 | 20.10 a 27 .10.2025'
    """
    t = limpar_texto(titulo)
    low = normalizar_chave(t)

    num_ed = None
    m_ed = re.search(r"edicao\s*n?[°º]?\s*(\d+)", low)
    if m_ed:
        num_ed = int(m_ed.group(1))
    else:
        m_ed_url = re.search(r"(?:edicao|ed)[_\-\s]*(\d{1,4})", normalizar_chave(url))
        if m_ed_url:
            num_ed = int(m_ed_url.group(1))

    # Captura intervalo de datas (aceita espaços acidentais antes do ponto, ex: '27 .10.2025')
    t_sem_esp_ponto = re.sub(r"\s*\.\s*", ".", t)
    m_per = re.search(
        r"(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?\s*(?:a|-|–)\s*(\d{1,2})\.(\d{1,2})\.(\d{2,4})",
        t_sem_esp_ponto,
    )

    data_inicio = ""
    data_fim = ""
    ano = ano_fallback
    mes_ref = None
    periodo_str = ""

    if m_per:
        d1, m1, y1, d2, m2, y2 = m_per.groups()
        ano_fim = int(y2) if len(y2) == 4 else (2000 + int(y2))
        if y1:
            ano_ini = int(y1) if len(y1) == 4 else (2000 + int(y1))
        else:
            ano_ini = ano_fim - 1 if int(m1) > int(m2) else ano_fim
        data_inicio = f"{ano_ini:04d}-{int(m1):02d}-{int(d1):02d}"
        data_fim = f"{ano_fim:04d}-{int(m2):02d}-{int(d2):02d}"
        ano = ano_fim
        mes_ref = int(m2)
        periodo_str = f"{int(d1):02d}.{int(m1):02d} a {int(d2):02d}.{int(m2):02d}.{ano_fim}"
    else:
        m_ano = re.search(r"\b(20\d{2})\b", f"{t} {url}")
        if m_ano:
            ano = int(m_ano.group(1))
        m_up = re.search(r"/uploads/(20\d{2})/(0[1-9]|1[0-2])/", url)
        if m_up:
            ano = ano or int(m_up.group(1))
            mes_ref = mes_ref or int(m_up.group(2))

    return num_ed, ano or 0, mes_ref, data_inicio, data_fim, periodo_str


def localizar_edicoes_semana_economica():
    """Varre todas as abas de anos em https://observatoriofindes.com.br/asemanaeconomica/."""
    resp = requests.get(URL_SEMANA_ECONOMICA, headers=HEADERS_HTTP, timeout=45)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    mapa_anos_paineis = {}
    anos_tabs = []
    for el in soup.find_all(["button", "a", "div", "li", "span"]):
        txt_el = limpar_texto(el.get_text(" ", strip=True))
        if re.fullmatch(r"20\d{2}", txt_el):
            ano_tab = int(txt_el)
            anos_tabs.append(ano_tab)
            ctrl = el.get("aria-controls") or (
                el.get("href", "").lstrip("#") if str(el.get("href", "")).startswith("#") else ""
            )
            if ctrl:
                mapa_anos_paineis[ctrl] = ano_tab

    paineis = soup.find_all(attrs={"role": "tabpanel"})
    if len(paineis) == len(anos_tabs) and anos_tabs:
        for painel, ano_tab in zip(paineis, anos_tabs):
            pid = painel.get("id")
            if pid:
                mapa_anos_paineis[pid] = ano_tab

    edicoes = []
    vistos = set()

    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        full_url = urljoin(URL_SEMANA_ECONOMICA, href)
        if full_url in vistos or ".pdf" not in full_url.lower():
            continue

        titulo_link = limpar_texto(a.get_text(" ", strip=True))
        nome_arq = os.path.basename(full_url.split("?")[0])
        low_comb = normalizar_chave(f"{titulo_link} {nome_arq}")

        if any(k in low_comb for k in ("privacidade", "lgpd", "compliance", "ouvidoria")):
            continue
        if not any(k in low_comb for k in ("edicao", "semana", "economica")):
            continue

        ano_painel = None
        curr = a.parent
        for _ in range(7):
            if not curr or getattr(curr, "name", None) in (None, "body", "html"):
                break
            cid = curr.get("id") or ""
            if cid in mapa_anos_paineis:
                ano_painel = mapa_anos_paineis[cid]
                break
            curr = curr.parent

        num_ed, ano, mes_ref, dt_ini, dt_fim, per_str = extrair_metadados_titulo_semana(
            titulo_link, full_url, ano_fallback=ano_painel
        )
        if not ano and not num_ed:
            continue

        chave_id = f"ed_{num_ed:04d}" if num_ed is not None else f"{ano:04d}_{dt_fim or nome_arq}"
        vistos.add(full_url)
        edicoes.append({
            "chave_id": chave_id,
            "numero_edicao": num_ed,
            "ano": ano,
            "mes_num": mes_ref,
            "data_inicio": dt_ini,
            "data_fim": dt_fim,
            "periodo_semana": per_str,
            "titulo": titulo_link or nome_arq,
            "arquivo": nome_arq,
            "url": full_url,
        })

    edicoes.sort(
        key=lambda x: (x["numero_edicao"] or 0, x["ano"] or 0, x["data_fim"] or ""),
        reverse=True,
    )

    unicas = {}
    for ed in edicoes:
        if ed["chave_id"] not in unicas:
            unicas[ed["chave_id"]] = ed

    lista_final = sorted(
        unicas.values(),
        key=lambda x: (x["numero_edicao"] or 0, x["ano"] or 0, x["data_fim"] or ""),
        reverse=True,
    )
    print(f"[SEMANA ECONÔMICA] {len(lista_final)} edições semanais localizadas em {URL_SEMANA_ECONOMICA}.")
    return lista_final


def filtrar_escopo_edicoes(todas_edicoes):
    if MODO_EXECUCAO == "teste_rapido":
        return todas_edicoes[:3]
    if MODO_EXECUCAO == "mensal":
        # No modo regular, verifica o ano atual (ou as 8 edições mais recentes), usando checkpoint para não rebaixar
        anos_alvo = {ANO_ATUAL - 1, ANO_ATUAL} if MES_ATUAL == 1 else {ANO_ATUAL}
        selecionadas = [e for e in todas_edicoes if e["ano"] in anos_alvo]
        return selecionadas if selecionadas else todas_edicoes[:8]
    if MODO_EXECUCAO == "historico_completo":
        return todas_edicoes
    raise ValueError(f"MODO_EXECUCAO inválido: {MODO_EXECUCAO}")


def extrair_conteudo_pdf(conteudo_bytes):
    paginas = []
    if TEM_PDFPLUMBER:
        with pdfplumber.open(BytesIO(conteudo_bytes)) as pdf:
            for idx, page in enumerate(pdf.pages, start=1):
                txt = page.extract_text() or ""
                if txt.strip():
                    paginas.append({"pagina": idx, "texto": txt})
    elif TEM_PYPDF:
        reader = PdfReader(BytesIO(conteudo_bytes))
        for idx, page in enumerate(reader.pages, start=1):
            txt = page.extract_text() or ""
            if txt.strip():
                paginas.append({"pagina": idx, "texto": txt})
    else:
        raise RuntimeError("Instale 'pdfplumber' ou 'pypdf' para ler os PDFs de A Semana Econômica.")
    return paginas


def extrair_indicadores_citados(texto):
    achados = re.findall(
        r"(?:[+-]?\d{1,3}(?:\.\d{3})*(?:,\d+)?\s*(?:%|p\.p\.|pontos|bilh[õo]es|milh[õo]es|mil))",
        texto,
        flags=re.I,
    )
    unicos = []
    for a in achados:
        a_l = limpar_texto(a)
        if a_l not in unicos:
            unicos.append(a_l)
    return "; ".join(unicos[:15])


def construir_resumo_sentencas(sentencas, max_chars=850):
    boas = []
    for s in sentencas:
        s_l = limpar_texto(s)
        if len(s_l) < 40 or len(s_l) > 380:
            continue
        low = normalizar_chave(s_l)
        if low.startswith(("fonte:", "elaboracao:", "nota:", "grafico ", "tabela ", "acesse o nosso site", "gerencia ")):
            continue
        boas.append(s_l)

    if not boas:
        return ""

    selecionadas = [boas[0]]
    for s in boas[1:]:
        if len(" ".join(selecionadas)) >= max_chars:
            break
        if re.search(r"\d", s) and s not in selecionadas:
            selecionadas.append(s)

    for s in boas[1:]:
        if len(" ".join(selecionadas)) >= max_chars:
            break
        if s not in selecionadas:
            selecionadas.append(s)

    resumo = " ".join(selecionadas)
    if len(resumo) > max_chars:
        resumo = resumo[:max_chars].rsplit(" ", 1)[0].rstrip(",;:") + "..."
    return resumo


def extrair_dados_semana(doc_pdf):
    texto_completo = "\n".join(p.get("texto", "") for p in doc_pdf.get("paginas", []))
    texto_limpo = limpar_texto(texto_completo)
    sentencas = re.split(r"(?<=[.!?])\s+", texto_limpo)

    # Agrupa sentenças por tema econômico
    por_tema = {}
    for s in sentencas:
        s_l = limpar_texto(s)
        if len(s_l) < 35:
            continue
        s_norm = normalizar_chave(s_l)
        for tema, palavras in TEMAS_SEMANA_ECONOMICA:
            if any(p in s_norm for p in palavras):
                por_tema.setdefault(tema, []).append(s_l)

    topicos = []
    temas_ordenados = sorted(por_tema.keys(), key=lambda t: len(por_tema[t]), reverse=True)
    for ordem, tema in enumerate(temas_ordenados, start=1):
        sents_tema = por_tema[tema]
        resumo_tema = construir_resumo_sentencas(sents_tema, max_chars=700)
        if not resumo_tema:
            continue
        topicos.append({
            "fonte": "A Semana Econômica - Observatório Findes",
            "numero_edicao": doc_pdf.get("numero_edicao"),
            "ano": doc_pdf.get("ano"),
            "mes_num": doc_pdf.get("mes_num"),
            "data_inicio": doc_pdf.get("data_inicio", ""),
            "data_fim": doc_pdf.get("data_fim", ""),
            "periodo_semana": doc_pdf.get("periodo_semana", ""),
            "ordem_tema": ordem,
            "tema": tema,
            "resumo_tema": resumo_tema,
            "indicadores_citados": extrair_indicadores_citados(" ".join(sents_tema)),
            "url_pdf": doc_pdf.get("url", ""),
        })

    reg_edicao = {
        "fonte": "A Semana Econômica - Observatório Findes",
        "codigo_ibge": "32",
        "uf": "ES",
        "numero_edicao": doc_pdf.get("numero_edicao"),
        "ano": doc_pdf.get("ano"),
        "mes_num": doc_pdf.get("mes_num"),
        "data_inicio": doc_pdf.get("data_inicio", ""),
        "data_fim": doc_pdf.get("data_fim", ""),
        "periodo_semana": doc_pdf.get("periodo_semana", ""),
        "titulo": doc_pdf.get("titulo", ""),
        "total_paginas": doc_pdf.get("total_paginas", 0),
        "temas_abordados": " | ".join(temas_ordenados),
        "indicadores_citados": extrair_indicadores_citados(texto_limpo),
        "resumo_executivo": construir_resumo_sentencas(sentencas, max_chars=950),
        "arquivo_origem": doc_pdf.get("arquivo", ""),
        "url_pdf": doc_pdf.get("url", ""),
    }

    return reg_edicao, topicos


def exportar_tabelas(base_bruta):
    edicoes = base_bruta.get("edicoes", {})
    lista_edicoes = []
    lista_topicos = []

    for _, doc_pdf in sorted(
        edicoes.items(),
        key=lambda kv: (kv[1].get("numero_edicao") or 0, kv[1].get("ano") or 0, kv[1].get("data_fim") or ""),
        reverse=True,
    ):
        reg_ed, regs_top = extrair_dados_semana(doc_pdf)
        lista_edicoes.append(reg_ed)
        lista_topicos.extend(regs_top)

    salvar_json(ARQUIVO_EDICOES_JSON, lista_edicoes)
    salvar_csv(ARQUIVO_EDICOES_CSV, lista_edicoes)

    salvar_json(ARQUIVO_TOPICOS_JSON, lista_topicos)
    salvar_csv(ARQUIVO_TOPICOS_CSV, lista_topicos)

    print(
        f"[SEMANA ECONÔMICA] Concluído! "
        f"Edições: {len(lista_edicoes)} ({ARQUIVO_EDICOES_CSV}) | "
        f"Tópicos por tema: {len(lista_topicos)} linhas ({ARQUIVO_TOPICOS_CSV})"
    )


def main():
    base_bruta = carregar_json(
        ARQUIVO_BRUTO,
        {
            "ultima_atualizacao": "",
            "url_pagina": URL_SEMANA_ECONOMICA,
            "edicoes": {},
        },
    )

    if MODO_EXECUCAO == "apenas_tabular":
        print(f"[MODO APENAS_TABULAR] Reprocessando tabelas a partir de {ARQUIVO_BRUTO}...")
        exportar_tabelas(base_bruta)
        return

    todas_edicoes = localizar_edicoes_semana_economica()
    alvo_edicoes = filtrar_escopo_edicoes(todas_edicoes)
    print(f"[SEMANA ECONÔMICA] Modo={MODO_EXECUCAO} | Edições no escopo: {len(alvo_edicoes)}")

    edicoes_salvas = base_bruta.setdefault("edicoes", {})

    for ed in alvo_edicoes:
        chave = ed["chave_id"]
        ja_existe = chave in edicoes_salvas and edicoes_salvas[chave].get("paginas")
        if ja_existe and not IGNORAR_CHECKPOINT:
            print(f"   -> [CHECKPOINT] Pulando {ed['titulo']} (já coletado).")
            continue

        try:
            resp = requests.get(ed["url"], headers=HEADERS_HTTP, timeout=60)
            resp.raise_for_status()
            conteudo = resp.content
            if b"%PDF" not in conteudo[:1024]:
                print(f"   [AVISO] {ed['titulo']}: arquivo não é PDF válido ({ed['url']}).")
                continue

            sha256 = hashlib.sha256(conteudo).hexdigest()
            paginas = extrair_conteudo_pdf(conteudo)
            edicoes_salvas[chave] = {
                **ed,
                "coletado_em": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "sha256": sha256,
                "total_paginas": len(paginas),
                "paginas": paginas,
            }
            print(f"   [OK] {ed['titulo']} | {len(paginas)} págs ({ed['arquivo']}).")

            base_bruta["ultima_atualizacao"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            salvar_json(ARQUIVO_BRUTO, base_bruta)
        except Exception as e:
            print(f"   [ERRO] {ed['titulo']} ({ed['url']}): {e}")

    base_bruta["ultima_atualizacao"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    salvar_json(ARQUIVO_BRUTO, base_bruta)
    exportar_tabelas(base_bruta)


if __name__ == "__main__":
    main()
