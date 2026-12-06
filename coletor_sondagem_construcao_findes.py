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

# Modos: 'mensal', 'historico_completo', 'teste_rapido', 'apenas_tabular'
MODO_EXECUCAO = os.getenv("MODO_EXECUCAO", "mensal").strip().lower()
IGNORAR_CHECKPOINT = os.getenv("IGNORAR_CHECKPOINT", "false").lower() == "true"

AGORA = datetime.now()
ANO_ATUAL = AGORA.year
MES_ATUAL = AGORA.month

URL_SONDAGEM_CONSTRUCAO = "https://observatoriofindes.com.br/sondagem-industria-da-construcao/"

PASTA_DADOS = "dados"
os.makedirs(PASTA_DADOS, exist_ok=True)

ARQUIVO_BRUTO = os.path.join(PASTA_DADOS, "sondagem_construcao_bruto.json")
ARQUIVO_SERIE_JSON = os.path.join(PASTA_DADOS, "sondagem_construcao_serie.json")
ARQUIVO_SERIE_CSV = os.path.join(PASTA_DADOS, "sondagem_construcao_serie.csv")
ARQUIVO_TABULAR_JSON = os.path.join(PASTA_DADOS, "sondagem_construcao_tabular.json")
ARQUIVO_TABULAR_CSV = os.path.join(PASTA_DADOS, "sondagem_construcao_tabular.csv")
ARQUIVO_PROBLEMAS_JSON = os.path.join(PASTA_DADOS, "sondagem_construcao_problemas.json")
ARQUIVO_PROBLEMAS_CSV = os.path.join(PASTA_DADOS, "sondagem_construcao_problemas.csv")

HEADERS_HTTP = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
}

MESES_MAP = {
    "jan": 1, "janeiro": 1,
    "fev": 2, "fevereiro": 2,
    "mar": 3, "marco": 3, "março": 3,
    "abr": 4, "abril": 4,
    "mai": 5, "maio": 5,
    "jun": 6, "junho": 6,
    "jul": 7, "julho": 7,
    "ago": 8, "agosto": 8,
    "set": 9, "setembro": 9,
    "out": 10, "outubro": 10,
    "nov": 11, "novembro": 11,
    "dez": 12, "dezembro": 12,
}

MESES_NOME = {
    1: "Jan", 2: "Fev", 3: "Mar", 4: "Abr", 5: "Mai", 6: "Jun",
    7: "Jul", 8: "Ago", 9: "Set", 10: "Out", 11: "Nov", 12: "Dez",
}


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


def eh_indice_valido(val):
    return val is not None and 0.0 <= float(val) <= 100.0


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


def anos_execucao_mensal():
    if MES_ATUAL <= 3:
        return {ANO_ATUAL - 1, ANO_ATUAL}
    return {ANO_ATUAL}


def extrair_periodo_construcao(texto, ano_fallback=None):
    """Extrai (ano, periodicidade, periodo_codigo, ordem_periodo, competencia) de edições trimestrais ou mensais."""
    low = normalizar_chave(texto)

    m_ano = re.search(r"\b(20\d{2})\b", low)
    ano = int(m_ano.group(1)) if m_ano else ano_fallback

    # 1. Trimestral (ex: '2º trimestre', '4o trim', '3T2025')
    m_tri = re.search(r"\b([1-4])\s*(?:o|º|°)?\s*(?:t(?:rim(?:estre)?)?)\b", low)
    if m_tri and ano:
        tri = int(m_tri.group(1))
        return ano, "trimestral", f"{tri}T", tri * 3, f"{ano}-{tri}T"

    # 2. Mensal (ex: 'Outubro', 'Janeiro/2019')
    m_mes = re.search(
        r"\b(janeiro|fevereiro|marco|abril|maio|junho|julho|agosto|setembro|outubro|novembro|dezembro|"
        r"jan|fev|mar|abr|mai|jun|jul|ago|set|out|nov|dez)\b",
        low,
    )
    if m_mes and ano:
        mes_str = m_mes.group(1)
        mes_num = MESES_MAP.get(mes_str) or MESES_MAP.get(mes_str[:3])
        if mes_num:
            return ano, "mensal", f"{mes_num:02d}", mes_num, f"{MESES_NOME[mes_num]}/{ano}"

    return ano, "", "", 0, str(ano) if ano else ""


def localizar_edicoes_construcao():
    """Varre todas as abas de anos na página da Sondagem Indústria da Construção (Observatório Findes)."""
    resp = requests.get(URL_SONDAGEM_CONSTRUCAO, headers=HEADERS_HTTP, timeout=45)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    # Mapeia abas/painéis de ano do WordPress/Elementor (2026, 2025, 2024...)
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
        full_url = urljoin(URL_SONDAGEM_CONSTRUCAO, href)
        if full_url in vistos or ".pdf" not in full_url.lower():
            continue

        titulo_link = limpar_texto(a.get_text(" ", strip=True))
        nome_arq = os.path.basename(full_url.split("?")[0])
        low_comb = normalizar_chave(f"{titulo_link} {nome_arq}")

        if not any(k in low_comb for k in ("sondagem", "construc", "edicao", "trimestre")):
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

        m_upload = re.search(r"/uploads/(20\d{2})/(0[1-9]|1[0-2])/", full_url)
        ano_upload = int(m_upload.group(1)) if m_upload else None

        ano, periodicidade, per_cod, ordem_per, comp = extrair_periodo_construcao(
            titulo_link, ano_fallback=ano_painel or ano_upload
        )
        if not per_cod:
            ano, periodicidade, per_cod, ordem_per, comp = extrair_periodo_construcao(
                nome_arq, ano_fallback=ano_painel or ano_upload
            )

        if not ano or not per_cod:
            continue

        chave_comp = f"{ano:04d}-{per_cod}"
        vistos.add(full_url)
        edicoes.append({
            "chave_comp": chave_comp,
            "ano": ano,
            "periodicidade": periodicidade,
            "periodo": per_cod,
            "ordem_periodo": ordem_per,
            "competencia": comp,
            "titulo": titulo_link or nome_arq,
            "arquivo": nome_arq,
            "url": full_url,
        })

    edicoes.sort(key=lambda x: (x["ano"], x["ordem_periodo"]), reverse=True)
    unicas = {}
    for ed in edicoes:
        if ed["chave_comp"] not in unicas:
            unicas[ed["chave_comp"]] = ed

    lista_final = sorted(unicas.values(), key=lambda x: (x["ano"], x["ordem_periodo"]), reverse=True)
    print(f"[SONDAGEM CONSTRUÇÃO] {len(lista_final)} edições localizadas em {URL_SONDAGEM_CONSTRUCAO}.")
    return lista_final


def filtrar_escopo_edicoes(todas_edicoes):
    if MODO_EXECUCAO == "teste_rapido":
        return todas_edicoes[:3]
    if MODO_EXECUCAO == "mensal":
        anos_alvo = anos_execucao_mensal()
        selecionadas = [e for e in todas_edicoes if e["ano"] in anos_alvo]
        return selecionadas if selecionadas else todas_edicoes[:4]
    if MODO_EXECUCAO == "historico_completo":
        return todas_edicoes
    raise ValueError(f"MODO_EXECUCAO inválido: {MODO_EXECUCAO}")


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
        raise RuntimeError("Instale 'pdfplumber' ou 'pypdf' para ler os PDFs da Sondagem da Construção.")

    return paginas, tabelas


def buscar_valor_regex(texto, padroes):
    for padrao in padroes:
        m = re.search(padrao, texto, flags=re.I | re.S)
        if m:
            val = normalizar_numero(m.group(1))
            if eh_indice_valido(val):
                return val
    return None


def extrair_metricas_construcao(doc_pdf):
    texto_paginas = [p.get("texto", "") for p in doc_pdf.get("paginas", [])]
    texto_completo = "\n".join(texto_paginas)
    texto_limpo = limpar_texto(texto_completo)
    texto_norm = normalizar_chave(texto_limpo)

    # Indicadores principais da Sondagem da Indústria da Construção (escala 0 a 100 pontos; UCO em %)
    atividade_es = buscar_valor_regex(
        texto_norm,
        [
            r"evolucao do nivel de atividade[^.\n]{0,120}?(?:alcancou|atingiu|registrou|marcou|ficou em|foi de|em)\s*(\d{1,2}[,.]\d)\s*pontos",
            r"nivel de atividade[^.\n]{0,100}?(?:alcancou|atingiu|registrou|marcou|ficou em)\s*(\d{1,2}[,.]\d)\s*pontos",
        ],
    )
    emprego_es = buscar_valor_regex(
        texto_norm,
        [
            r"(?:evolucao do )?numero de empregados[^.\n]{0,120}?(?:alcancou|atingiu|registrou|marcou|ficou em|foi de)\s*(\d{1,2}[,.]\d)\s*pontos",
        ],
    )
    uco_es_pct = buscar_valor_regex(
        texto_norm,
        [
            r"(?:utilizacao da capacidade operacional|uco)[^.\n]{0,120}?(?:alcancou|atingiu|registrou|marcou|ficou em|foi de|em)\s*(\d{1,2}(?:[,.]\d)?)\s*%",
        ],
    )
    atividade_usual_es = buscar_valor_regex(
        texto_norm,
        [
            r"(?:nivel de atividade efetivo em relacao ao usual|em relacao ao usual)[^.\n]{0,120}?(?:alcancou|atingiu|registrou|marcou|ficou em)\s*(\d{1,2}[,.]\d)\s*pontos",
        ],
    )
    exp_atividade_es = buscar_valor_regex(
        texto_norm,
        [
            r"expectativa(?:s)?[^.\n]{0,70}?nivel de atividade[^.\n]{0,100}?(?:alcancou|atingiu|registrou|marcou|ficou em)\s*(\d{1,2}[,.]\d)\s*pontos",
        ],
    )
    exp_novos_emp_es = buscar_valor_regex(
        texto_norm,
        [
            r"(?:novos empreendimentos e servicos|novos empreendimentos)[^.\n]{0,100}?(?:alcancou|atingiu|registrou|marcou|ficou em)\s*(\d{1,2}[,.]\d)\s*pontos",
        ],
    )
    exp_compras_es = buscar_valor_regex(
        texto_norm,
        [
            r"compras de insumos[^.\n]{0,100}?(?:alcancou|atingiu|registrou|marcou|ficou em)\s*(\d{1,2}[,.]\d)\s*pontos",
        ],
    )
    exp_emprego_es = buscar_valor_regex(
        texto_norm,
        [
            r"expectativa(?:s)?[^.\n]{0,70}?numero de empregados[^.\n]{0,100}?(?:alcancou|atingiu|registrou|marcou|ficou em)\s*(\d{1,2}[,.]\d)\s*pontos",
        ],
    )
    intencao_inv_es = buscar_valor_regex(
        texto_norm,
        [
            r"intencao de investimento[^.\n]{0,120}?(?:alcancou|atingiu|registrou|marcou|ficou em|foi de)\s*(\d{1,2}[,.]\d)\s*pontos",
        ],
    )
    margem_lucro_es = buscar_valor_regex(
        texto_norm,
        [
            r"margem de lucro[^.\n]{0,110}?(?:alcancou|atingiu|registrou|marcou|ficou em)\s*(\d{1,2}[,.]\d)\s*pontos",
        ],
    )
    sit_financeira_es = buscar_valor_regex(
        texto_norm,
        [
            r"situacao financeira[^.\n]{0,110}?(?:alcancou|atingiu|registrou|marcou|ficou em)\s*(\d{1,2}[,.]\d)\s*pontos",
        ],
    )
    acesso_credito_es = buscar_valor_regex(
        texto_norm,
        [
            r"acesso ao credito[^.\n]{0,110}?(?:alcancou|atingiu|registrou|marcou|ficou em)\s*(\d{1,2}[,.]\d)\s*pontos",
        ],
    )

    # Metadados (amostra e período de coleta)
    amostra_total = None
    m_amostra = re.search(r"perfil da amostra[^:]*:\s*(\d+)\s*empresas", texto_limpo, flags=re.I)
    if m_amostra:
        amostra_total = int(m_amostra.group(1))

    m_per = re.search(r"per[ií]odo de coleta\s*:\s*([^.\n]{5,65})", texto_limpo, flags=re.I)
    periodo_coleta = limpar_texto(m_per.group(1)) if m_per else ""

    # Extração de tabelas estruturadas + fallback de tabela para preencher campos faltantes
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
            rot_norm = normalizar_chave(rotulo)
            for c_idx in range(1, len(r)):
                v_num = normalizar_numero(r[c_idx])
                if v_num is None:
                    continue
                col_nm = limpar_texto(cab[c_idx]) if c_idx < len(cab) else f"Coluna_{c_idx + 1}"
                linhas_tabular.append({
                    "fonte": "Sondagem Indústria da Construção - Observatório Findes",
                    "ano": doc_pdf["ano"],
                    "periodicidade": doc_pdf["periodicidade"],
                    "periodo": doc_pdf["periodo"],
                    "competencia": doc_pdf["competencia"],
                    "pagina": tbl.get("pagina"),
                    "tabela_ordem": t_idx,
                    "indicador": rotulo,
                    "coluna": col_nm,
                    "valor": v_num,
                    "url_pdf": doc_pdf.get("url", ""),
                })

                # Complementa os indicadores principais se vierem em tabela
                if eh_indice_valido(v_num):
                    if "evolucao do nivel de atividade" in rot_norm and atividade_es is None:
                        atividade_es = v_num
                    elif "numero de empregados" in rot_norm and "expectativa" not in rot_norm and emprego_es is None:
                        emprego_es = v_num
                    elif ("utilizacao da capacidade" in rot_norm or "uco" in rot_norm) and uco_es_pct is None:
                        uco_es_pct = v_num
                    elif "intencao de investimento" in rot_norm and intencao_inv_es is None:
                        intencao_inv_es = v_num

    # Extração do ranking de principais problemas enfrentados pela indústria da construção
    problemas_edicao = []
    problemas_conhecidos = [
        "Taxa de juros elevada",
        "Falta ou alto custo de trabalhador qualificado",
        "Elevada carga tributária",
        "Demanda interna insuficiente",
        "Falta ou alto custo de matéria-prima",
        "Inadimplência dos clientes",
        "Competição acirrada do mercado",
        "Burocracia excessiva",
        "Falta de capital de giro",
        "Acesso difícil ao crédito",
        "Insegurança jurídica",
    ]
    for prob in problemas_conhecidos:
        p_norm = normalizar_chave(prob)
        m_p = re.search(rf"{re.escape(p_norm)}[^.\n%]{{0,55}}?(\d{{1,2}}[,.]\d|\d{{1,2}})\s*%", texto_norm)
        if m_p:
            pct = normalizar_numero(m_p.group(1))
            if pct is not None and 0 < pct <= 100:
                problemas_edicao.append({
                    "ano": doc_pdf["ano"],
                    "periodicidade": doc_pdf["periodicidade"],
                    "periodo": doc_pdf["periodo"],
                    "competencia": doc_pdf["competencia"],
                    "problema": prob,
                    "percentual_empresas_pct": pct,
                    "url_pdf": doc_pdf.get("url", ""),
                })

    problemas_edicao.sort(key=lambda x: x["percentual_empresas_pct"], reverse=True)
    for rank, item in enumerate(problemas_edicao, start=1):
        item["ranking_problema"] = rank

    reg_serie = {
        "codigo_ibge": "32",
        "uf": "ES",
        "ano": doc_pdf["ano"],
        "periodicidade": doc_pdf["periodicidade"],
        "periodo": doc_pdf["periodo"],
        "competencia": doc_pdf["competencia"],
        "atividade_es": atividade_es,
        "emprego_es": emprego_es,
        "uco_es_pct": uco_es_pct,
        "atividade_em_relacao_usual_es": atividade_usual_es,
        "expectativa_atividade_es": exp_atividade_es,
        "expectativa_novos_empreendimentos_es": exp_novos_emp_es,
        "expectativa_compras_insumos_es": exp_compras_es,
        "expectativa_emprego_es": exp_emprego_es,
        "intencao_investimento_es": intencao_inv_es,
        "margem_lucro_es": margem_lucro_es,
        "situacao_financeira_es": sit_financeira_es,
        "acesso_credito_es": acesso_credito_es,
        "principal_problema": problemas_edicao[0]["problema"] if problemas_edicao else "",
        "principal_problema_pct": problemas_edicao[0]["percentual_empresas_pct"] if problemas_edicao else None,
        "amostra_total_empresas": amostra_total,
        "periodo_coleta": periodo_coleta,
        "arquivo_origem": doc_pdf.get("arquivo", ""),
        "url_pdf": doc_pdf.get("url", ""),
    }

    return reg_serie, linhas_tabular, problemas_edicao


def exportar_tabelas(base_bruta):
    edicoes = base_bruta.get("edicoes", {})
    serie = []
    tabular = []
    problemas = []

    for _, doc_pdf in sorted(edicoes.items(), key=lambda kv: (kv[1].get("ano", 0), kv[1].get("ordem_periodo", 0))):
        reg_s, regs_t, regs_p = extrair_metricas_construcao(doc_pdf)
        serie.append(reg_s)
        tabular.extend(regs_t)
        problemas.extend(regs_p)

    salvar_json(ARQUIVO_SERIE_JSON, serie)
    salvar_csv(ARQUIVO_SERIE_CSV, serie)

    salvar_json(ARQUIVO_TABULAR_JSON, tabular)
    salvar_csv(ARQUIVO_TABULAR_CSV, tabular)

    salvar_json(ARQUIVO_PROBLEMAS_JSON, problemas)
    salvar_csv(ARQUIVO_PROBLEMAS_CSV, problemas)

    print(
        f"[SONDAGEM CONSTRUÇÃO] Concluído! "
        f"Série: {len(serie)} edições ({ARQUIVO_SERIE_CSV}) | "
        f"Tabelas extraídas: {len(tabular)} linhas ({ARQUIVO_TABULAR_CSV}) | "
        f"Problemas: {len(problemas)} registros ({ARQUIVO_PROBLEMAS_CSV})"
    )


def main():
    base_bruta = carregar_json(
        ARQUIVO_BRUTO,
        {
            "ultima_atualizacao": "",
            "url_pagina": URL_SONDAGEM_CONSTRUCAO,
            "edicoes": {},
        },
    )

    if MODO_EXECUCAO == "apenas_tabular":
        print(f"[MODO APENAS_TABULAR] Reprocessando tabelas a partir de {ARQUIVO_BRUTO}...")
        exportar_tabelas(base_bruta)
        return

    todas_edicoes = localizar_edicoes_construcao()
    alvo_edicoes = filtrar_escopo_edicoes(todas_edicoes)
    print(f"[SONDAGEM CONSTRUÇÃO] Modo={MODO_EXECUCAO} | Edições no escopo: {len(alvo_edicoes)}")

    edicoes_salvas = base_bruta.setdefault("edicoes", {})

    for ed in alvo_edicoes:
        chave = ed["chave_comp"]
        ja_existe = chave in edicoes_salvas and edicoes_salvas[chave].get("paginas")
        if ja_existe and not IGNORAR_CHECKPOINT and ed["ano"] < ANO_ATUAL:
            print(f"   -> [CHECKPOINT] Pulando {ed['competencia']} (já coletado).")
            continue

        try:
            resp = requests.get(ed["url"], headers=HEADERS_HTTP, timeout=60)
            resp.raise_for_status()
            conteudo = resp.content
            if b"%PDF" not in conteudo[:1024]:
                print(f"   [AVISO] {ed['competencia']}: arquivo não é PDF válido ({ed['url']}).")
                continue

            sha256 = hashlib.sha256(conteudo).hexdigest()
            if ja_existe and edicoes_salvas[chave].get("sha256") == sha256 and not IGNORAR_CHECKPOINT:
                print(f"   -> [SEM ALTERAÇÃO] {ed['competencia']} ({ed['arquivo']}).")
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
            print(f"   [OK] {ed['competencia']} | {len(paginas)} págs, {len(tabelas)} tabelas ({ed['arquivo']}).")

            base_bruta["ultima_atualizacao"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            salvar_json(ARQUIVO_BRUTO, base_bruta)
        except Exception as e:
            print(f"   [ERRO] {ed['competencia']} ({ed['url']}): {e}")

    base_bruta["ultima_atualizacao"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    salvar_json(ARQUIVO_BRUTO, base_bruta)
    exportar_tabelas(base_bruta)


if __name__ == "__main__":
    main()
