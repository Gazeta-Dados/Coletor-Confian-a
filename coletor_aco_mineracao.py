import os
import re
import csv
import json
import hashlib
import unicodedata
from io import BytesIO
from datetime import datetime
from urllib.parse import urljoin, urlparse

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

# ==============================================================================
# CONFIGURAÇÕES GERAIS (PADRÃO OBSERVATÓRIO FINDES / GAZETA DADOS)
# ==============================================================================
# Modos: 'historico_completo' (padrão: varre todo o histórico disponível com checkpoint SHA-256),
#        'anual' (ano atual + anterior), 'teste_rapido', 'apenas_tabular'
MODO_EXECUCAO = os.getenv("MODO_EXECUCAO", "historico_completo").strip().lower()
IGNORAR_CHECKPOINT = os.getenv("IGNORAR_CHECKPOINT", "false").lower() == "true"

# Controle de blocos: 'todos' (padrão) ou lista separada por vírgula:
# Exemplos: 'aco_brasil', 'pelotas', 'mineracao_geral', 'aco_brasil,pelotas'
BLOCOS_ATIVOS_RAW = os.getenv("BLOCOS_ATIVOS", "todos").strip().lower()

AGORA = datetime.now()
ANO_ATUAL = AGORA.year

PASTA_DADOS = "dados"
os.makedirs(PASTA_DADOS, exist_ok=True)

# Saídas consolidadas (com JSON de tabulação separado, igual aos coletores Findes)
ARQUIVO_BRUTO = os.path.join(PASTA_DADOS, "aco_mineracao_bruto.json")
ARQUIVO_SERIE_JSON = os.path.join(PASTA_DADOS, "aco_mineracao_serie.json")
ARQUIVO_SERIE_CSV = os.path.join(PASTA_DADOS, "aco_mineracao_serie.csv")
ARQUIVO_TABULAR_JSON = os.path.join(PASTA_DADOS, "aco_mineracao_tabular.json")
ARQUIVO_TABULAR_CSV = os.path.join(PASTA_DADOS, "aco_mineracao_tabular.csv")

HEADERS_HTTP = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
}

FONTES_BLOCOS = {
    "aco_brasil": {
        "nome": "Instituto Aço Brasil (Anuário Estatístico)",
        "urls": [
            "https://www.acobrasil.org.br/site/publicacoes/",
        ],
    },
    "pelotas": {
        "nome": "Vale S.A. - Relatórios de Produção e Financeiros (Pelotas e Briquetes - Sistema Sudeste)",
        "urls": [
            "https://www.vale.com/pt/informacoes-para-o-mercado",
        ],
    },
    "mineracao_geral": {
        "nome": "Panorama Geral da Mineração (IBRAM / ANM)",
        "urls": [
            "https://ibram.org.br/publicacoes/",
            "https://www.gov.br/anm/pt-br/centrais-de-conteudo/publicacoes/serie-estatisticas-e-economia-mineral/anuario-mineral/anuario-mineral-brasileiro",
        ],
    },
}


# ==============================================================================
# UTILITÁRIOS COMPARTILHADOS
# ==============================================================================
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


def gerar_slug(txt):
    chave = normalizar_chave(txt)
    slug = re.sub(r"[^a-z0-9\s\-]", "", chave).strip()
    return re.sub(r"[\s\-]+", "_", slug)[:80]


def normalizar_numero(val):
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return round(float(val), 2)
    s = limpar_texto(val)
    if not s or s.lower() in ("-", "–", "—", "n/d", "na", "nan", "null", "none"):
        return None
    s_limpo = re.sub(r"[^\d,.\-]", "", s)
    if not s_limpo or s_limpo in ("-", ".", ","):
        return None
    if "," in s_limpo and "." in s_limpo:
        s_limpo = s_limpo.replace(".", "").replace(",", ".")
    elif "," in s_limpo:
        s_limpo = s_limpo.replace(",", ".")
    try:
        return round(float(s_limpo), 2)
    except ValueError:
        return None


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


def resolver_blocos_ativos():
    todos = ["aco_brasil", "pelotas", "mineracao_geral"]
    if not BLOCOS_ATIVOS_RAW or BLOCOS_ATIVOS_RAW in ("todos", "all", "*"):
        return todos
    selecionados = [b.strip() for b in BLOCOS_ATIVOS_RAW.split(",") if b.strip() in todos]
    return selecionados if selecionados else todos


def extrair_ano_documento(texto, url=""):
    m_txt = re.search(r"\b(20\d{2})\b", str(texto or ""))
    if m_txt:
        return int(m_txt.group(1))
    m_url = re.search(r"/(20\d{2})/", str(url or ""))
    if m_url:
        return int(m_url.group(1))
    m_arq = re.search(r"(20\d{2})", os.path.basename(str(url or "")))
    if m_arq:
        return int(m_arq.group(1))
    return None


def resolver_link_pdf(href, session):
    """Se já for .pdf retorna; se for subpágina HTML do mesmo domínio, entra e extrai o .pdf."""
    caminho = urlparse(href).path.lower()
    if caminho.endswith(".pdf"):
        return href
    dominio_origem = urlparse(href).netloc.lower()
    if not dominio_origem:
        return None
    try:
        r = session.get(href, headers=HEADERS_HTTP, timeout=30)
        if r.status_code != 200 or "text/html" not in r.headers.get("Content-Type", ""):
            return None
        soup = BeautifulSoup(r.text, "html.parser")
        for a in soup.find_all("a", href=True):
            sub = urljoin(href, a["href"]).strip()
            if urlparse(sub).path.lower().endswith(".pdf"):
                return sub
    except Exception:
        return None
    return None


def extrair_conteudo_pdf(conteudo_bytes):
    paginas = []
    tabelas = []
    if TEM_PDFPLUMBER:
        with pdfplumber.open(BytesIO(conteudo_bytes)) as pdf:
            for idx, page in enumerate(pdf.pages, start=1):
                txt = page.extract_text() or ""
                if txt.strip():
                    paginas.append({"pagina": idx, "texto": txt})
                for tbl in page.extract_tables() or []:
                    linhas_limpas = [
                        [limpar_texto(c) for c in row]
                        for row in tbl
                        if any(limpar_texto(c) for c in row)
                    ]
                    if len(linhas_limpas) >= 2:
                        tabelas.append({"pagina": idx, "linhas": linhas_limpas})
    elif TEM_PYPDF:
        reader = PdfReader(BytesIO(conteudo_bytes))
        for idx, page in enumerate(reader.pages, start=1):
            txt = page.extract_text() or ""
            if txt.strip():
                paginas.append({"pagina": idx, "texto": txt})
    else:
        raise RuntimeError("Instale 'pdfplumber' ou 'pypdf' para ler os PDFs.")
    return paginas, tabelas


# ==============================================================================
# BLOCO 1: INSTITUTO AÇO BRASIL (ANUÁRIO ESTATÍSTICO - HISTÓRICO COMPLETO)
# ==============================================================================
def localizar_pdfs_aco_brasil(session):
    url_base = FONTES_BLOCOS["aco_brasil"]["urls"][0]
    edicoes = []
    vistos = set()

    try:
        resp = session.get(url_base, headers=HEADERS_HTTP, timeout=45)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")

        for a in soup.find_all("a", href=True):
            href = urljoin(url_base, a["href"]).strip()
            container = a.find_parent(["article", "div", "li", "section"])
            texto_bloco = limpar_texto(container.get_text(" ", strip=True)) if container else limpar_texto(a.get_text(" ", strip=True))
            low_comb = normalizar_chave(f"{texto_bloco} {href}")

            if "anuario" not in low_comb:
                continue
            if len(texto_bloco) > 450:
                continue

            pdf_url = resolver_link_pdf(href, session)
            if not pdf_url or pdf_url in vistos:
                continue

            titulo_limpo = re.sub(r"\bSAIBA MAIS\b", "", texto_bloco, flags=re.I).strip()
            titulo_limpo = re.sub(r"\s+", " ", titulo_limpo)
            nome_arq = os.path.basename(urlparse(pdf_url).path)
            if len(titulo_limpo) < 5:
                titulo_limpo = os.path.splitext(nome_arq)[0].replace("_", " ")

            ano = extrair_ano_documento(titulo_limpo, pdf_url) or ANO_ATUAL
            chave_id = f"aco_brasil_anuario_{ano}_{gerar_slug(nome_arq)[:40]}"

            vistos.add(pdf_url)
            edicoes.append({
                "chave_id": chave_id,
                "bloco": "aco_brasil",
                "fonte": FONTES_BLOCOS["aco_brasil"]["nome"],
                "ano": ano,
                "trimestre": "",
                "titulo": titulo_limpo,
                "arquivo": nome_arq,
                "url": pdf_url,
            })
    except Exception as e:
        print(f"   [AVISO BLOCO AÇO BRASIL] Falha ao varrer {url_base}: {e}")

    edicoes.sort(key=lambda x: (x["ano"], x["titulo"]), reverse=True)
    print(f"[BLOCO 1 - AÇO BRASIL] {len(edicoes)} anuários localizados.")
    return edicoes


# ==============================================================================
# BLOCO 2: PRODUÇÃO DE PELOTAS E BRIQUETES - VALE (SISTEMA SUDESTE)
# ==============================================================================
def extrair_trimestre_vale(texto):
    low = normalizar_chave(texto)
    m_tri = re.search(r"\b([1-4])\s*(?:t|q)\s*(?:20)?(\d{2})\b", low)
    if m_tri:
        tri = int(m_tri.group(1))
        ano = 2000 + int(m_tri.group(2))
        return ano, f"{tri}T"
    m_tri_ext = re.search(r"\b([1-4])[º°o]?\s*trimestre", low)
    m_ano = re.search(r"\b(20\d{2})\b", low)
    if m_tri_ext and m_ano:
        return int(m_ano.group(1)), f"{int(m_tri_ext.group(1))}T"
    return (int(m_ano.group(1)) if m_ano else None), ""


def localizar_pdfs_pelotas(session):
    url_base = FONTES_BLOCOS["pelotas"]["urls"][0]
    edicoes = []
    vistos = set()

    try:
        resp = session.get(url_base, headers=HEADERS_HTTP, timeout=45)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")

        candidatos = []
        for a in soup.find_all("a", href=True):
            href = urljoin(url_base, a["href"]).strip()
            container = a.find_parent(["tr", "li", "article", "div"])
            ctx = limpar_texto(container.get_text(" ", strip=True)) if container and len(container.get_text()) < 350 else ""
            titulo = limpar_texto(a.get_text(" ", strip=True))
            candidatos.append((href, f"{titulo} {ctx}".strip()))

        for m_pdf in re.finditer(r'https?://[^"\'\s<>]+\.pdf(?:\?[^"\'\s<>]*)?', resp.text, flags=re.I):
            u_raw = m_pdf.group(0).replace("\\/", "/")
            candidatos.append((u_raw, os.path.basename(urlparse(u_raw).path)))

        for href, texto_ref in candidatos:
            low_comb = normalizar_chave(f"{texto_ref} {href}")
            eh_producao = any(k in low_comb for k in ("relatorio de producao", "producao e vendas", "production and sales", "relatorio_de_producao"))
            eh_financeiro = any(k in low_comb for k in ("release de resultados", "relatorio financeiro", "desempenho da vale", "financial report", "earnings release"))
            if not (eh_producao or eh_financeiro):
                continue

            ano, tri_str = extrair_trimestre_vale(f"{texto_ref} {href}")
            if not ano:
                ano = extrair_ano_documento(texto_ref, href) or 0

            pdf_url = resolver_link_pdf(href, session)
            if not pdf_url or pdf_url in vistos:
                continue

            nome_arq = os.path.basename(urlparse(pdf_url).path)
            titulo_limpo = texto_ref if len(texto_ref) >= 6 else os.path.splitext(nome_arq)[0].replace("_", " ")
            tipo_doc_vale = "financeiro" if eh_financeiro and not eh_producao else "producao"
            periodo_tag = f"{ano}_{tri_str}" if tri_str else f"{ano}"
            chave_id = f"vale_pelotas_{tipo_doc_vale}_{periodo_tag}_{gerar_slug(nome_arq)[:35]}"

            vistos.add(pdf_url)
            edicoes.append({
                "chave_id": chave_id,
                "bloco": "pelotas",
                "subtipo_documento": tipo_doc_vale,
                "fonte": FONTES_BLOCOS["pelotas"]["nome"],
                "ano": ano,
                "trimestre": tri_str,
                "titulo": titulo_limpo,
                "arquivo": nome_arq,
                "url": pdf_url,
            })
    except Exception as e:
        print(f"   [AVISO BLOCO PELOTAS - VALE] Falha ao varrer {url_base}: {e}")

    edicoes.sort(key=lambda x: (x["ano"], x.get("trimestre", ""), x["titulo"]), reverse=True)
    print(f"[BLOCO 2 - PELOTAS VALE (HISTÓRICO COMPLETO)] {len(edicoes)} relatórios localizados.")
    return edicoes


# ==============================================================================
# BLOCO 3: DADOS GERAIS DE MINERAÇÃO (IBRAM / ANM)
# ==============================================================================
def localizar_pdfs_mineracao_geral(session):
    edicoes = []
    vistos = set()

    for url_base in FONTES_BLOCOS["mineracao_geral"]["urls"]:
        try:
            resp = session.get(url_base, headers=HEADERS_HTTP, timeout=45)
            resp.raise_for_status()
            soup = BeautifulSoup(resp.text, "html.parser")

            for a in soup.find_all("a", href=True):
                href = urljoin(url_base, a["href"]).strip()
                titulo = limpar_texto(a.get_text(" ", strip=True))
                low_comb = normalizar_chave(f"{titulo} {href}")

                if not any(k in low_comb for k in ("economia mineral", "dados do setor", "anuario mineral", "cfem", "desempenho do setor", "balanco mineral")):
                    continue

                pdf_url = resolver_link_pdf(href, session)
                if not pdf_url or pdf_url in vistos:
                    continue

                nome_arq = os.path.basename(urlparse(pdf_url).path)
                titulo_final = titulo if len(titulo) >= 5 else os.path.splitext(nome_arq)[0].replace("-", " ").replace("_", " ")
                ano = extrair_ano_documento(titulo_final, pdf_url) or ANO_ATUAL
                chave_id = f"mineracao_{ano}_{gerar_slug(titulo_final)}"

                vistos.add(pdf_url)
                edicoes.append({
                    "chave_id": chave_id,
                    "bloco": "mineracao_geral",
                    "fonte": FONTES_BLOCOS["mineracao_geral"]["nome"],
                    "ano": ano,
                    "trimestre": "",
                    "titulo": titulo_final,
                    "arquivo": nome_arq,
                    "url": pdf_url,
                })
        except Exception as e:
            print(f"   [AVISO BLOCO MINERAÇÃO] Falha ao varrer {url_base}: {e}")

    edicoes.sort(key=lambda x: (x["ano"], x["titulo"]), reverse=True)
    print(f"[BLOCO 3 - MINERAÇÃO GERAL] {len(edicoes)} documentos localizados.")
    return edicoes


# ==============================================================================
# PARSER ESTRUTURADO (SÉRIE CONSOLIDADA + TABULAR SEPARADO)
# ==============================================================================
def buscar_valor_regex(texto, padroes):
    for padrao in padroes:
        m = re.search(padrao, texto, flags=re.I | re.S)
        if m:
            val = normalizar_numero(m.group(1))
            if val is not None:
                return val
    return None


def extrair_metricas_documento(doc_pdf):
    bloco = doc_pdf.get("bloco", "")
    texto_completo = "\n".join(p.get("texto", "") for p in doc_pdf.get("paginas", []))
    texto_norm = normalizar_chave(limpar_texto(texto_completo))

    # 1. Extração tabular completa (vai para aco_mineracao_tabular.json/.csv)
    linhas_tabular = []
    for t_idx, tbl in enumerate(doc_pdf.get("tabelas", []), start=1):
        linhas = tbl.get("linhas") or []
        if len(linhas) < 2:
            continue
        cab = linhas[0]
        for r in linhas[1:]:
            rotulo = limpar_texto(r[0]) if r else ""
            if not rotulo or len(rotulo) < 2:
                continue
            for c_idx in range(1, len(r)):
                v_num = normalizar_numero(r[c_idx])
                if v_num is None:
                    continue
                col_nm = limpar_texto(cab[c_idx]) if c_idx < len(cab) else f"Coluna_{c_idx + 1}"
                linhas_tabular.append({
                    "bloco": bloco,
                    "fonte": doc_pdf.get("fonte", ""),
                    "ano_documento": doc_pdf.get("ano"),
                    "trimestre": doc_pdf.get("trimestre", ""),
                    "titulo_documento": doc_pdf.get("titulo", ""),
                    "pagina": tbl.get("pagina"),
                    "tabela_ordem": t_idx,
                    "indicador_ou_produto": rotulo,
                    "coluna": col_nm,
                    "valor_bruto": limpar_texto(r[c_idx]),
                    "valor_numerico": v_num,
                    "url_pdf": doc_pdf.get("url", ""),
                })

    # 2. Métricas de resumo por bloco (vai para aco_mineracao_serie.json/.csv)
    reg_serie = {
        "bloco": bloco,
        "fonte": doc_pdf.get("fonte", ""),
        "ano_documento": doc_pdf.get("ano"),
        "trimestre": doc_pdf.get("trimestre", ""),
        "titulo_documento": doc_pdf.get("titulo", ""),
        # Indicadores Aço Brasil
        "producao_aco_bruto_mil_t": None,
        "producao_laminados_mil_t": None,
        "vendas_internas_aco_mil_t": None,
        "consumo_aparente_aco_mil_t": None,
        "exportacoes_aco_mil_t": None,
        "importacoes_aco_mil_t": None,
        # Indicadores Pelotas & Briquetes (Vale - Sistema Sudeste / Tubarão)
        "producao_pelotas_sistema_sudeste_mil_t": None,
        "producao_briquetes_sistema_sudeste_mil_t": None,
        "producao_pelotas_total_vale_mil_t": None,
        "producao_briquetes_total_vale_mil_t": None,
        "preco_realizado_pelotas_usd_t": None,
        "ebitda_pelotas_mi_usd": None,
        "receita_liquida_pelotas_mi_usd": None,
        # Indicadores Mineração Geral
        "faturamento_setor_mineral_bi_brl": None,
        "producao_minerio_ferro_mi_t": None,
        "cfem_arrecadacao_bi_brl": None,
        "exportacoes_minerais_bi_usd": None,
        # Metadados
        "total_paginas": doc_pdf.get("total_paginas", 0),
        "total_tabelas_extraidas": len(doc_pdf.get("tabelas", [])),
        "arquivo_origem": doc_pdf.get("arquivo", ""),
        "url_pdf": doc_pdf.get("url", ""),
    }

    if bloco == "aco_brasil":
        reg_serie["producao_aco_bruto_mil_t"] = buscar_valor_regex(
            texto_norm,
            [r"producao de aco bruto[^.\n]{0,80}?(\d{1,3}(?:\.\d{3})*(?:,\d+)?)\s*(?:mil\s*t|milhoes\s*de\s*t)"],
        )
        reg_serie["producao_laminados_mil_t"] = buscar_valor_regex(
            texto_norm,
            [r"laminados[^.\n]{0,80}?(\d{1,3}(?:\.\d{3})*(?:,\d+)?)\s*(?:mil\s*t|milhoes\s*de\s*t)"],
        )
        reg_serie["vendas_internas_aco_mil_t"] = buscar_valor_regex(
            texto_norm,
            [r"vendas internas[^.\n]{0,80}?(\d{1,3}(?:\.\d{3})*(?:,\d+)?)\s*(?:mil\s*t|milhoes\s*de\s*t)"],
        )
        reg_serie["consumo_aparente_aco_mil_t"] = buscar_valor_regex(
            texto_norm,
            [r"consumo aparente[^.\n]{0,80}?(\d{1,3}(?:\.\d{3})*(?:,\d+)?)\s*(?:mil\s*t|milhoes\s*de\s*t)"],
        )
        reg_serie["exportacoes_aco_mil_t"] = buscar_valor_regex(
            texto_norm,
            [r"exportacoes[^.\n]{0,80}?(\d{1,3}(?:\.\d{3})*(?:,\d+)?)\s*(?:mil\s*t|milhoes\s*de\s*t)"],
        )
        reg_serie["importacoes_aco_mil_t"] = buscar_valor_regex(
            texto_norm,
            [r"importacoes[^.\n]{0,80}?(\d{1,3}(?:\.\d{3})*(?:,\d+)?)\s*(?:mil\s*t|milhoes\s*de\s*t)"],
        )

    elif bloco == "pelotas":
        for tbl in doc_pdf.get("tabelas", []):
            linhas = tbl.get("linhas") or []
            txt_tbl = normalizar_chave(" ".join(" ".join(r) for r in linhas))
            if not any(k in txt_tbl for k in ("pelot", "briquet", "tubarao", "sudeste")):
                continue

            secao_atual = ""
            for r in linhas:
                rot = normalizar_chave(r[0] if r else "")
                if "briquet" in rot:
                    secao_atual = "briquetes"
                elif "pelot" in rot:
                    secao_atual = "pelotas"

                vals = [normalizar_numero(c) for c in r[1:] if normalizar_numero(c) is not None]
                if not vals:
                    continue

                if "briquet" in rot and ("sudeste" in rot or "tubarao" in rot):
                    if reg_serie["producao_briquetes_sistema_sudeste_mil_t"] is None:
                        reg_serie["producao_briquetes_sistema_sudeste_mil_t"] = vals[0]
                elif "briquet" in rot and reg_serie["producao_briquetes_total_vale_mil_t"] is None:
                    reg_serie["producao_briquetes_total_vale_mil_t"] = vals[0]
                elif ("sudeste" in rot or "tubarao" in rot) and secao_atual == "briquetes":
                    if reg_serie["producao_briquetes_sistema_sudeste_mil_t"] is None:
                        reg_serie["producao_briquetes_sistema_sudeste_mil_t"] = vals[0]
                elif "sudeste" in rot or "tubarao" in rot:
                    if reg_serie["producao_pelotas_sistema_sudeste_mil_t"] is None:
                        reg_serie["producao_pelotas_sistema_sudeste_mil_t"] = vals[0]
                elif rot in ("pelotas", "total pelotas", "producao de pelotas") and reg_serie["producao_pelotas_total_vale_mil_t"] is None:
                    reg_serie["producao_pelotas_total_vale_mil_t"] = vals[0]
                elif "preco realizado" in rot and "pelot" in txt_tbl and reg_serie["preco_realizado_pelotas_usd_t"] is None:
                    reg_serie["preco_realizado_pelotas_usd_t"] = vals[0]
                elif "ebitda" in rot and ("pelot" in rot or "pelot" in txt_tbl) and reg_serie["ebitda_pelotas_mi_usd"] is None:
                    reg_serie["ebitda_pelotas_mi_usd"] = vals[0]
                elif "receita" in rot and ("pelot" in rot or "pelot" in txt_tbl) and reg_serie["receita_liquida_pelotas_mi_usd"] is None:
                    reg_serie["receita_liquida_pelotas_mi_usd"] = vals[0]

        if reg_serie["producao_pelotas_sistema_sudeste_mil_t"] is None:
            reg_serie["producao_pelotas_sistema_sudeste_mil_t"] = buscar_valor_regex(
                texto_norm,
                [
                    r"pelotas[^.\n]{0,180}?sistema sudeste[^.\n]{0,60}?(\d{1,3}(?:\.\d{3})*(?:,\d+)?)",
                    r"sistema sudeste[^.\n]{0,120}?pelotas[^.\n]{0,60}?(\d{1,3}(?:\.\d{3})*(?:,\d+)?)",
                ],
            )
        if reg_serie["producao_briquetes_sistema_sudeste_mil_t"] is None:
            reg_serie["producao_briquetes_sistema_sudeste_mil_t"] = buscar_valor_regex(
                texto_norm,
                [
                    r"briquetes?[^.\n]{0,160}?(?:sistema sudeste|tubarao)[^.\n]{0,60}?(\d{1,3}(?:\.\d{3})*(?:,\d+)?)",
                    r"(?:sistema sudeste|tubarao)[^.\n]{0,120}?briquetes?[^.\n]{0,60}?(\d{1,3}(?:\.\d{3})*(?:,\d+)?)",
                ],
            )
        if reg_serie["producao_pelotas_total_vale_mil_t"] is None:
            reg_serie["producao_pelotas_total_vale_mil_t"] = buscar_valor_regex(
                texto_norm,
                [r"producao de pelotas[^.\n]{0,90}?(\d{1,3}(?:\.\d{3})*(?:,\d+)?)"],
            )
        if reg_serie["producao_briquetes_total_vale_mil_t"] is None:
            reg_serie["producao_briquetes_total_vale_mil_t"] = buscar_valor_regex(
                texto_norm,
                [r"producao de briquetes?[^.\n]{0,90}?(\d{1,3}(?:\.\d{3})*(?:,\d+)?)"],
            )
        if reg_serie["preco_realizado_pelotas_usd_t"] is None:
            reg_serie["preco_realizado_pelotas_usd_t"] = buscar_valor_regex(
                texto_norm,
                [r"preco realizado[^.\n]{0,80}?pelotas[^.\n]{0,60}?us\$\s*(\d{1,3}(?:[,.]\d+)?)"],
            )
        if reg_serie["ebitda_pelotas_mi_usd"] is None:
            reg_serie["ebitda_pelotas_mi_usd"] = buscar_valor_regex(
                texto_norm,
                [r"ebitda[^.\n]{0,80}?pelotas[^.\n]{0,60}?us\$\s*(\d{1,3}(?:\.\d{3})*(?:,\d+)?)"],
            )
        if reg_serie["receita_liquida_pelotas_mi_usd"] is None:
            reg_serie["receita_liquida_pelotas_mi_usd"] = buscar_valor_regex(
                texto_norm,
                [r"receita[^.\n]{0,80}?pelotas[^.\n]{0,60}?us\$\s*(\d{1,3}(?:\.\d{3})*(?:,\d+)?)"],
            )

    elif bloco == "mineracao_geral":
        reg_serie["faturamento_setor_mineral_bi_brl"] = buscar_valor_regex(
            texto_norm,
            [r"faturamento[^.\n]{0,80}?r\$\s*(\d{1,3}(?:\.\d{3})*(?:,\d+)?)\s*bilh"],
        )
        reg_serie["producao_minerio_ferro_mi_t"] = buscar_valor_regex(
            texto_norm,
            [r"minerio de ferro[^.\n]{0,80}?(\d{1,3}(?:\.\d{3})*(?:,\d+)?)\s*milh"],
        )
        reg_serie["cfem_arrecadacao_bi_brl"] = buscar_valor_regex(
            texto_norm,
            [r"cfem[^.\n]{0,80}?r\$\s*(\d{1,3}(?:\.\d{3})*(?:,\d+)?)\s*bilh"],
        )
        reg_serie["exportacoes_minerais_bi_usd"] = buscar_valor_regex(
            texto_norm,
            [r"exportacoes[^.\n]{0,80}?us\$\s*(\d{1,3}(?:\.\d{3})*(?:,\d+)?)\s*bilh"],
        )

    return reg_serie, linhas_tabular


def filtrar_escopo(edicoes):
    if MODO_EXECUCAO == "teste_rapido":
        return edicoes[:2]
    if MODO_EXECUCAO == "anual":
        selecionadas = [e for e in edicoes if e["ano"] >= (ANO_ATUAL - 1)]
        return selecionadas if selecionadas else edicoes[:3]
    if MODO_EXECUCAO == "historico_completo":
        return edicoes
    raise ValueError(f"MODO_EXECUCAO inválido: {MODO_EXECUCAO}")


def exportar_tabelas(base_bruta):
    edicoes = base_bruta.get("edicoes", {})
    serie = []
    tabular = []

    for _, doc_pdf in sorted(
        edicoes.items(),
        key=lambda kv: (kv[1].get("bloco", ""), kv[1].get("ano", 0), kv[1].get("trimestre", ""), kv[1].get("titulo", "")),
        reverse=True,
    ):
        reg_s, regs_t = extrair_metricas_documento(doc_pdf)
        serie.append(reg_s)
        tabular.extend(regs_t)

    salvar_json(ARQUIVO_SERIE_JSON, serie)
    salvar_csv(ARQUIVO_SERIE_CSV, serie)

    # JSON e CSV de tabulação completamente separados conforme solicitado
    salvar_json(ARQUIVO_TABULAR_JSON, tabular)
    salvar_csv(ARQUIVO_TABULAR_CSV, tabular)

    print(
        f"[AÇO & MINERAÇÃO] Exportação concluída! "
        f"Série: {len(serie)} docs ({ARQUIVO_SERIE_JSON}) | "
        f"Tabulação separada: {len(tabular)} linhas ({ARQUIVO_TABULAR_JSON})"
    )


def main():
    blocos_ativos = resolver_blocos_ativos()
    print(f"[AÇO & MINERAÇÃO] Modo={MODO_EXECUCAO} | Blocos ativos={blocos_ativos}")

    base_bruta = carregar_json(
        ARQUIVO_BRUTO,
        {
            "ultima_atualizacao": "",
            "edicoes": {},
        },
    )

    if MODO_EXECUCAO == "apenas_tabular":
        print(f"[MODO APENAS_TABULAR] Reprocessando tabulação a partir de {ARQUIVO_BRUTO}...")
        exportar_tabelas(base_bruta)
        return

    session = requests.Session()
    descobertas = []

    if "aco_brasil" in blocos_ativos:
        descobertas.extend(filtrar_escopo(localizar_pdfs_aco_brasil(session)))
    if "pelotas" in blocos_ativos:
        descobertas.extend(filtrar_escopo(localizar_pdfs_pelotas(session)))
    if "mineracao_geral" in blocos_ativos:
        descobertas.extend(filtrar_escopo(localizar_pdfs_mineracao_geral(session)))

    edicoes_salvas = base_bruta.setdefault("edicoes", {})

    for ed in descobertas:
        chave = ed["chave_id"]
        ja_existe = chave in edicoes_salvas and edicoes_salvas[chave].get("paginas")
        if ja_existe and not IGNORAR_CHECKPOINT and ed["ano"] < ANO_ATUAL:
            print(f"   -> [CHECKPOINT] Pulando [{ed['bloco']}] {ed['titulo']} (já coletado).")
            continue

        try:
            resp = session.get(ed["url"], headers=HEADERS_HTTP, timeout=90)
            resp.raise_for_status()
            conteudo = resp.content
            if b"%PDF" not in conteudo[:1024]:
                print(f"   [AVISO] {ed['titulo']}: conteúdo não é PDF válido ({ed['url']}).")
                continue

            sha256 = hashlib.sha256(conteudo).hexdigest()
            if ja_existe and edicoes_salvas[chave].get("sha256") == sha256 and not IGNORAR_CHECKPOINT:
                print(f"   -> [SEM ALTERAÇÃO] [{ed['bloco']}] {ed['titulo']}.")
                continue

            paginas, tabelas = extrair_conteudo_pdf(conteudo)
            edicoes_salvas[chave] = {
                **ed,
                "coletado_em": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "sha256": sha256,
                "total_paginas": len(paginas),
                "paginas": paginas,
                "tabelas": tabelas,
            }
            print(f"   [OK] [{ed['bloco']}] {ed['titulo']} | {len(paginas)} págs, {len(tabelas)} tabelas.")

            base_bruta["ultima_atualizacao"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            salvar_json(ARQUIVO_BRUTO, base_bruta)
        except Exception as e:
            print(f"   [ERRO] [{ed['bloco']}] {ed['titulo']} ({ed['url']}): {e}")

    base_bruta["ultima_atualizacao"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    salvar_json(ARQUIVO_BRUTO, base_bruta)
    exportar_tabelas(base_bruta)


if __name__ == "__main__":
    main()
