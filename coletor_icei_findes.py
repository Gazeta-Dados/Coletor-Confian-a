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

# Modos de execução (padrão TCE-ES): 'mensal', 'historico_completo', 'teste_rapido', 'apenas_tabular'
MODO_EXECUCAO = os.getenv("MODO_EXECUCAO", "mensal").strip().lower()
IGNORAR_CHECKPOINT = os.getenv("IGNORAR_CHECKPOINT", "false").lower() == "true"

AGORA = datetime.now()
ANO_ATUAL = AGORA.year
MES_ATUAL = AGORA.month

URL_ICEI_FINDES = "https://observatoriofindes.com.br/icei-es/"

PASTA_DADOS = "dados"
os.makedirs(PASTA_DADOS, exist_ok=True)

ARQUIVO_BRUTO = os.path.join(PASTA_DADOS, "icei_findes_bruto.json")
ARQUIVO_MENSAL_JSON = os.path.join(PASTA_DADOS, "icei_findes_mensal.json")
ARQUIVO_MENSAL_CSV = os.path.join(PASTA_DADOS, "icei_findes_mensal.csv")
ARQUIVO_TABULAR_JSON = os.path.join(PASTA_DADOS, "icei_findes_tabular.json")
ARQUIVO_TABULAR_CSV = os.path.join(PASTA_DADOS, "icei_findes_tabular.csv")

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
    """O ICEI varia estritamente entre 0 e 100 pontos."""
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
    """Na virada do ano (janeiro), inclui o ano anterior para garantir dezembro consolidado."""
    if MES_ATUAL == 1:
        return {ANO_ATUAL - 1, ANO_ATUAL}
    return {ANO_ATUAL}


def extrair_mes_ano(texto):
    """Extrai (ano, mes_num) de strings como 'novembro/2026', 'abr/2026', 'ICEI-ES_Outubro-2026.pdf', 'out/25'."""
    low = normalizar_chave(texto)
    m = re.search(
        r"\b(janeiro|fevereiro|marco|abril|maio|junho|julho|agosto|setembro|outubro|novembro|dezembro|"
        r"jan|fev|mar|abr|mai|jun|jul|ago|set|out|nov|dez)"
        r"[\s/_.\-]*(?:de\s*)?(20\d{2}|\d{2})\b",
        low,
    )
    if not m:
        return None, None
    mes_str = m.group(1)
    mes_num = MESES_MAP.get(mes_str) or MESES_MAP.get(mes_str[:3])
    ano_raw = int(m.group(2))
    ano = ano_raw if ano_raw >= 2000 else (2000 + ano_raw)
    if mes_num and 2010 <= ano <= 2050:
        return ano, mes_num
    return None, None


def localizar_edicoes_icei():
    """Varre a página do Observatório Findes (todas as abas de anos) e retorna os PDFs mensais do ICEI-ES."""
    resp = requests.get(URL_ICEI_FINDES, headers=HEADERS_HTTP, timeout=45)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    # Mapeia abas/painéis de ano do Elementor/WordPress (2026, 2025, 2024...)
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
        full_url = urljoin(URL_ICEI_FINDES, href)
        if full_url in vistos:
            continue

        if ".pdf" not in full_url.lower():
            continue

        titulo_link = limpar_texto(a.get_text(" ", strip=True))
        nome_arq = os.path.basename(full_url.split("?")[0])
        texto_comb = f"{titulo_link} {nome_arq}"
        low_comb = normalizar_chave(texto_comb)

        if "icei" not in low_comb and "confianca" not in low_comb:
            continue

        # Descobre o ano no painel pai como fallback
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

        ano, mes_num = extrair_mes_ano(titulo_link)
        if not ano or not mes_num:
            ano, mes_num = extrair_mes_ano(nome_arq)

        if not ano and ano_painel:
            ano = ano_painel

        if not ano or not mes_num:
            continue

        vistos.add(full_url)
        edicoes.append({
            "chave_comp": f"{ano:04d}-{mes_num:02d}",
            "ano": ano,
            "mes_num": mes_num,
            "mes": MESES_NOME[mes_num],
            "competencia": f"{MESES_NOME[mes_num]}/{ano}",
            "titulo": titulo_link or nome_arq,
            "arquivo": nome_arq,
            "url": full_url,
        })

    # Ordena do mais recente para o mais antigo e remove duplicatas da mesma competência
    edicoes.sort(key=lambda x: (x["ano"], x["mes_num"]), reverse=True)
    unicas = {}
    for ed in edicoes:
        if ed["chave_comp"] not in unicas:
            unicas[ed["chave_comp"]] = ed

    lista_final = sorted(unicas.values(), key=lambda x: (x["ano"], x["mes_num"]), reverse=True)
    print(f"[ICEI-FINDES] {len(lista_final)} edições mensais localizadas em {URL_ICEI_FINDES}.")
    return lista_final


def filtrar_escopo_edicoes(todas_edicoes):
    if MODO_EXECUCAO == "teste_rapido":
        return todas_edicoes[:3]
    if MODO_EXECUCAO == "mensal":
        anos_alvo = anos_execucao_mensal()
        selecionadas = [e for e in todas_edicoes if e["ano"] in anos_alvo]
        return selecionadas if selecionadas else todas_edicoes[:3]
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
        raise RuntimeError("Instale 'pdfplumber' ou 'pypdf' para ler os boletins PDF do ICEI-ES.")

    return paginas, tabelas


def extrair_numeros_linha_tabela(texto_linha):
    """Retorna todos os números decimais válidos (0..100) em uma linha de tabela."""
    achados = re.findall(r"\b(\d{1,2}[,.]\d|\d{2,3})\b", texto_linha)
    nums = []
    for a in achados:
        n = normalizar_numero(a)
        if eh_indice_valido(n):
            nums.append(n)
    return nums


def extrair_tabela1_componentes(doc_pdf):
    """
    Extrai a Tabela 1 (Componentes do ICEI - Espírito Santo e Brasil) para o mês atual,
    além de capturar os meses de referência (mês anterior e mesmo mês do ano anterior) para eventual preenchimento.
    """
    res_atual = {
        "icei_es": None,
        "icei_condicoes_atuais_es": None,
        "icei_expectativas_es": None,
        "icei_brasil": None,
        "icei_condicoes_atuais_brasil": None,
        "icei_expectativas_brasil": None,
    }
    referencias_extras = {}

    # 1. Tentativa via tabelas estruturadas do pdfplumber
    for tbl in doc_pdf.get("tabelas", []):
        linhas = tbl.get("linhas") or []
        texto_tbl = normalizar_chave(" ".join(" ".join(r) for r in linhas))
        if "condicoes atuais" not in texto_tbl or "expectativas" not in texto_tbl:
            continue

        meses_cols = []
        for r in linhas[:4]:
            candidatos_m = []
            for cel in r:
                a, m = extrair_mes_ano(cel)
                if a and m:
                    candidatos_m.append((a, m))
            if len(candidatos_m) >= 3:
                meses_cols = candidatos_m
                break

        for r in linhas:
            rot = normalizar_chave(r[0] if r else "")
            vals = [normalizar_numero(c) for c in r[1:] if eh_indice_valido(normalizar_numero(c))]
            if len(vals) < 6:
                continue

            campo_es = campo_br = None
            if "condic" in rot and "atua" in rot:
                campo_es, campo_br = "icei_condicoes_atuais_es", "icei_condicoes_atuais_brasil"
            elif "expectat" in rot:
                campo_es, campo_br = "icei_expectativas_es", "icei_expectativas_brasil"
            elif rot in ("icei", "icei geral", "indice de confianca"):
                campo_es, campo_br = "icei_es", "icei_brasil"

            if campo_es:
                res_atual[campo_es] = vals[2]
                res_atual[campo_br] = vals[5]
                if len(meses_cols) >= 6:
                    for idx_es, idx_br in [(0, 3), (1, 4)]:
                        chave_ref = f"{meses_cols[idx_es][0]:04d}-{meses_cols[idx_es][1]:02d}"
                        ref = referencias_extras.setdefault(
                            chave_ref,
                            {"ano": meses_cols[idx_es][0], "mes_num": meses_cols[idx_es][1]},
                        )
                        ref[campo_es] = vals[idx_es]
                        ref[campo_br] = vals[idx_br]

    # 2. Fallback via texto corrido das páginas (cobre PDFs onde a tabela não tem bordas desenhadas)
    if res_atual["icei_es"] is None or res_atual["icei_expectativas_es"] is None:
        texto_completo = "\n".join(p.get("texto", "") for p in doc_pdf.get("paginas", []))
        for linha in texto_completo.splitlines():
            l_norm = normalizar_chave(linha)
            nums = extrair_numeros_linha_tabela(linha)
            if len(nums) >= 6:
                if "condic" in l_norm and "atua" in l_norm and res_atual["icei_condicoes_atuais_es"] is None:
                    res_atual["icei_condicoes_atuais_es"] = nums[2]
                    res_atual["icei_condicoes_atuais_brasil"] = nums[5]
                elif "expectat" in l_norm and res_atual["icei_expectativas_es"] is None:
                    res_atual["icei_expectativas_es"] = nums[2]
                    res_atual["icei_expectativas_brasil"] = nums[5]
                elif re.match(r"^icei\b", l_norm) and "condic" not in l_norm and "expectat" not in l_norm and res_atual["icei_es"] is None:
                    res_atual["icei_es"] = nums[2]
                    res_atual["icei_brasil"] = nums[5]

    return res_atual, referencias_extras


def buscar_valor_por_padroes(texto, padroes):
    for padrao in padroes:
        m = re.search(padrao, texto, flags=re.I | re.S)
        if m:
            val = normalizar_numero(m.group(1))
            if eh_indice_valido(val):
                return val
    return None


def extrair_metricas_edicao(doc_pdf):
    """Extrai todas as métricas estruturadas de uma edição mensal do ICEI-ES."""
    texto_paginas = [p.get("texto", "") for p in doc_pdf.get("paginas", [])]
    texto_completo = "\n".join(texto_paginas)
    texto_limpo = limpar_texto(texto_completo)
    texto_norm = normalizar_chave(texto_limpo)

    # 1. Tabela 1 (Componentes ES e Brasil)
    comp, refs_extras = extrair_tabela1_componentes(doc_pdf)

    # Fallback textual caso alguma edição antiga tenha layout sem a Tabela 1 de 6 colunas
    if comp["icei_es"] is None:
        comp["icei_es"] = buscar_valor_por_padroes(
            texto_norm,
            [
                r"icei[\-\s]*es[^.\n]{0,90}?(?:alcancou|atingiu|registrou|marcou|ficou em|chegou a|foi de)\s*(\d{1,2}[,.]\d)\s*pontos",
                r"com\s*(\d{1,2}[,.]\d)\s*pontos,\s*(?:o\s*)?(?:icei|indice de confianca)",
            ],
        )
    if comp["icei_brasil"] is None:
        comp["icei_brasil"] = buscar_valor_por_padroes(
            texto_norm,
            [
                r"icei\s*(?:do\s*brasil|nacional)[^.\n]{0,120}?(?:alcancou|atingiu|registrou|marcou|ficou em|\()\s*(\d{1,2}[,.]\d)\s*pontos",
            ],
        )
    if comp["icei_condicoes_atuais_es"] is None:
        comp["icei_condicoes_atuais_es"] = buscar_valor_por_padroes(
            texto_norm,
            [
                r"indice de condicoes atuais[^.\n]{0,100}?(?:registrando|alcancou|atingiu|marcou|ficou em|passando[^.\n]{0,30}para)\s*(\d{1,2}[,.]\d)\s*pontos",
            ],
        )
    if comp["icei_expectativas_es"] is None:
        comp["icei_expectativas_es"] = buscar_valor_por_padroes(
            texto_norm,
            [
                r"indice de expectativas[^.\n]{0,100}?(?:alcancou|alcancar|atingiu|registrou|marcou|ficou em|para)\s*(\d{1,2}[,.]\d)\s*pontos",
            ],
        )

    # 2. Média histórica do ICEI-ES
    media_hist = buscar_valor_por_padroes(
        texto_norm,
        [
            r"media\s+historica[^\d]{0,25}(\d{1,2}[,.]\d)",
        ],
    )

    # 3. Subíndices detalhados (Economia Brasileira, Economia Estadual/Capixaba e Própria Empresa)
    # Divide o texto em blocos de Condições Atuais e Expectativas (normalmente página 3)
    texto_p3 = normalizar_chave(limpar_texto(texto_paginas[2])) if len(texto_paginas) >= 3 else texto_norm

    bloco_cond = texto_p3
    bloco_exp = texto_p3
    pos_cond = texto_p3.find("indice de condicoes atuais")
    pos_exp = texto_p3.find("indice de expectativas")
    if pos_cond != -1 and pos_exp != -1:
        if pos_cond < pos_exp:
            bloco_cond = texto_p3[pos_cond:pos_exp]
            bloco_exp = texto_p3[pos_exp:]
        else:
            bloco_exp = texto_p3[pos_exp:pos_cond]
            bloco_cond = texto_p3[pos_cond:]

    cond_br = buscar_valor_por_padroes(
        bloco_cond,
        [
            r"economia brasileira[^.\n]{0,110}?(?:de|em|alcancou|atingiu|registrou|marcou|com|\()\s*(\d{1,2}[,.]\d)\s*pontos",
        ],
    )
    cond_es = buscar_valor_por_padroes(
        bloco_cond,
        [
            r"economia (?:capixaba|estadual|do espirito santo)[^.\n]{0,110}?(?:de|em|alcancou|atingiu|registrou|marcou|com|\()\s*(\d{1,2}[,.]\d)\s*pontos",
        ],
    )
    cond_emp = buscar_valor_por_padroes(
        bloco_cond,
        [
            r"(?:propria\s+empresa|com\s+a\s+empresa|das\s+empresas)[^.\n]{0,110}?(?:de|em|alcancou|atingiu|registrou|marcou|com|\()\s*(\d{1,2}[,.]\d)\s*pontos",
        ],
    )

    exp_br = buscar_valor_por_padroes(
        bloco_exp,
        [
            r"economia brasileira[^.\n]{0,130}?(?:de|em|alcancou|atingiu|registrou|marcou|com|\()\s*(\d{1,2}[,.]\d)\s*pontos",
        ],
    )
    exp_es = buscar_valor_por_padroes(
        bloco_exp,
        [
            r"economia (?:capixaba|estadual|do espirito santo)[^.\n]{0,130}?(?:de|em|alcancou|atingiu|registrou|marcou|com|\()\s*(\d{1,2}[,.]\d)\s*pontos",
        ],
    )
    exp_emp = buscar_valor_por_padroes(
        bloco_exp,
        [
            r"(?:propria\s+empresa|com\s+a\s+empresa|para\s+a\s+empresa|das\s+empresas)[^.\n]{0,130}?(?:de|em|alcancou|atingiu|registrou|marcou|com|\()\s*(\d{1,2}[,.]\d)\s*pontos",
        ],
    )

    # 4. Metadados da publicação (Número, Perfil da Amostra, Período de Coleta)
    m_num_ed = re.search(r"n[uú]mero\s*(\d+)", texto_limpo, flags=re.I)
    edicao_num = int(m_num_ed.group(1)) if m_num_ed else None

    amostra_total = amostra_peq = amostra_med_grd = None
    m_amostra = re.search(
        r"perfil da amostra[^:]*:\s*(\d+)\s*empresas(?:,\s*sendo\s*(\d+)\s*pequeno porte\s*e\s*(\d+)\s*m[eé]dio\s*\+?\s*grande porte)?",
        texto_limpo,
        flags=re.I,
    )
    if m_amostra:
        amostra_total = int(m_amostra.group(1))
        if m_amostra.group(2):
            amostra_peq = int(m_amostra.group(2))
        if m_amostra.group(3):
            amostra_med_grd = int(m_amostra.group(3))

    m_periodo = re.search(r"per[ií]odo de coleta\s*:\s*([^.\n]{5,60})", texto_limpo, flags=re.I)
    periodo_coleta = limpar_texto(m_periodo.group(1)) if m_periodo else ""

    icei_es = comp["icei_es"]
    situacao = ""
    if icei_es is not None:
        if icei_es > 50.0:
            situacao = "Confiança"
        elif icei_es < 50.0:
            situacao = "Falta de Confiança"
        else:
            situacao = "Neutralidade"

    registro = {
        "codigo_ibge": "32",
        "uf": "ES",
        "ano": doc_pdf["ano"],
        "mes_num": doc_pdf["mes_num"],
        "mes": MESES_NOME[doc_pdf["mes_num"]],
        "competencia": doc_pdf["competencia"],
        "edicao_numero": edicao_num,
        "icei_es": icei_es,
        "icei_condicoes_atuais_es": comp["icei_condicoes_atuais_es"],
        "icei_expectativas_es": comp["icei_expectativas_es"],
        "icei_brasil": comp["icei_brasil"],
        "icei_condicoes_atuais_brasil": comp["icei_condicoes_atuais_brasil"],
        "icei_expectativas_brasil": comp["icei_expectativas_brasil"],
        "media_historica_es": media_hist,
        "condicoes_atuais_economia_brasileira_es": cond_br,
        "condicoes_atuais_economia_estadual_es": cond_es,
        "condicoes_atuais_empresa_es": cond_emp,
        "expectativas_economia_brasileira_es": exp_br,
        "expectativas_economia_estadual_es": exp_es,
        "expectativas_empresa_es": exp_emp,
        "var_mensal_icei_es_pts": None,
        "var_interanual_icei_es_pts": None,
        "situacao_confianca_es": situacao,
        "amostra_total_empresas": amostra_total,
        "amostra_pequeno_porte": amostra_peq,
        "amostra_medio_grande_porte": amostra_med_grd,
        "periodo_coleta": periodo_coleta,
        "arquivo_origem": doc_pdf.get("arquivo", ""),
        "url_pdf": doc_pdf.get("url", ""),
    }

    return registro, refs_extras


def exportar_tabelas(base_bruta):
    edicoes = base_bruta.get("edicoes", {})
    mapa_mensal = {}
    mapa_refs = {}

    for chave_comp, doc_pdf in sorted(edicoes.items()):
        reg, refs_extras = extrair_metricas_edicao(doc_pdf)
        mapa_mensal[chave_comp] = reg
        for k_ref, v_ref in refs_extras.items():
            mapa_refs.setdefault(k_ref, {}).update(v_ref)

    # Preenche lacunas de meses que eventualmente não tenham PDF publicado usando a Tabela 1 das edições seguintes
    for k_ref, v_ref in mapa_refs.items():
        if k_ref not in mapa_mensal and v_ref.get("icei_es") is not None:
            ano_r = v_ref["ano"]
            mes_r = v_ref["mes_num"]
            icei_r = v_ref.get("icei_es")
            sit_r = "Confiança" if icei_r > 50.0 else ("Falta de Confiança" if icei_r < 50.0 else "Neutralidade")
            mapa_mensal[k_ref] = {
                "codigo_ibge": "32",
                "uf": "ES",
                "ano": ano_r,
                "mes_num": mes_r,
                "mes": MESES_NOME[mes_r],
                "competencia": f"{MESES_NOME[mes_r]}/{ano_r}",
                "edicao_numero": None,
                "icei_es": icei_r,
                "icei_condicoes_atuais_es": v_ref.get("icei_condicoes_atuais_es"),
                "icei_expectativas_es": v_ref.get("icei_expectativas_es"),
                "icei_brasil": v_ref.get("icei_brasil"),
                "icei_condicoes_atuais_brasil": v_ref.get("icei_condicoes_atuais_brasil"),
                "icei_expectativas_brasil": v_ref.get("icei_expectativas_brasil"),
                "media_historica_es": None,
                "condicoes_atuais_economia_brasileira_es": None,
                "condicoes_atuais_economia_estadual_es": None,
                "condicoes_atuais_empresa_es": None,
                "expectativas_economia_brasileira_es": None,
                "expectativas_economia_estadual_es": None,
                "expectativas_empresa_es": None,
                "var_mensal_icei_es_pts": None,
                "var_interanual_icei_es_pts": None,
                "situacao_confianca_es": sit_r,
                "amostra_total_empresas": None,
                "amostra_pequeno_porte": None,
                "amostra_medio_grande_porte": None,
                "periodo_coleta": "Backfill via Tabela 1 de edição posterior",
                "arquivo_origem": "",
                "url_pdf": "",
            }

    # Calcula variações mensal (m/m-1) e interanual (m/m-12) em pontos
    for chave_comp, reg in mapa_mensal.items():
        val_atual = reg.get("icei_es")
        if val_atual is None:
            continue

        ano = reg["ano"]
        mes = reg["mes_num"]
        ano_ant, mes_ant = (ano - 1, 12) if mes == 1 else (ano, mes - 1)
        chave_ant = f"{ano_ant:04d}-{mes_ant:02d}"
        chave_12m = f"{ano - 1:04d}-{mes:02d}"

        if chave_ant in mapa_mensal and mapa_mensal[chave_ant].get("icei_es") is not None:
            reg["var_mensal_icei_es_pts"] = round(val_atual - mapa_mensal[chave_ant]["icei_es"], 2)
        if chave_12m in mapa_mensal and mapa_mensal[chave_12m].get("icei_es") is not None:
            reg["var_interanual_icei_es_pts"] = round(val_atual - mapa_mensal[chave_12m]["icei_es"], 2)

    linhas_mensais = [mapa_mensal[k] for k in sorted(mapa_mensal.keys())]

    colunas_mensal = [
        "codigo_ibge", "uf", "ano", "mes_num", "mes", "competencia", "edicao_numero",
        "icei_es", "icei_condicoes_atuais_es", "icei_expectativas_es",
        "icei_brasil", "icei_condicoes_atuais_brasil", "icei_expectativas_brasil",
        "media_historica_es",
        "condicoes_atuais_economia_brasileira_es", "condicoes_atuais_economia_estadual_es", "condicoes_atuais_empresa_es",
        "expectativas_economia_brasileira_es", "expectativas_economia_estadual_es", "expectativas_empresa_es",
        "var_mensal_icei_es_pts", "var_interanual_icei_es_pts", "situacao_confianca_es",
        "amostra_total_empresas", "amostra_pequeno_porte", "amostra_medio_grande_porte",
        "periodo_coleta", "arquivo_origem", "url_pdf",
    ]

    salvar_json(ARQUIVO_MENSAL_JSON, linhas_mensais)
    salvar_csv(ARQUIVO_MENSAL_CSV, linhas_mensais, colunas_mensal)

    # Gera também visão tabular longa (tidy) ideal para gráficos comparativos ES x Brasil e subíndices
    mapa_indicadores_longo = [
        ("icei_es", "Espírito Santo", "Geral", "ICEI Geral"),
        ("icei_condicoes_atuais_es", "Espírito Santo", "Componente", "ICEI - Condições Atuais"),
        ("icei_expectativas_es", "Espírito Santo", "Componente", "ICEI - Expectativas"),
        ("icei_brasil", "Brasil", "Geral", "ICEI Geral"),
        ("icei_condicoes_atuais_brasil", "Brasil", "Componente", "ICEI - Condições Atuais"),
        ("icei_expectativas_brasil", "Brasil", "Componente", "ICEI - Expectativas"),
        ("media_historica_es", "Espírito Santo", "Referência", "Média Histórica ICEI-ES"),
        ("condicoes_atuais_economia_brasileira_es", "Espírito Santo", "Condições Atuais", "Economia Brasileira"),
        ("condicoes_atuais_economia_estadual_es", "Espírito Santo", "Condições Atuais", "Economia Estadual"),
        ("condicoes_atuais_empresa_es", "Espírito Santo", "Condições Atuais", "Própria Empresa"),
        ("expectativas_economia_brasileira_es", "Espírito Santo", "Expectativas", "Economia Brasileira"),
        ("expectativas_economia_estadual_es", "Espírito Santo", "Expectativas", "Economia Estadual"),
        ("expectativas_empresa_es", "Espírito Santo", "Expectativas", "Própria Empresa"),
    ]

    linhas_longas = []
    for r in linhas_mensais:
        for campo, esfera, dimensao, indicador in mapa_indicadores_longo:
            val = r.get(campo)
            if val is None:
                continue
            linhas_longas.append({
                "fonte": "Observatório Findes / CNI (ICEI-ES)",
                "esfera": esfera,
                "codigo_ibge": "32" if esfera == "Espírito Santo" else "1",
                "ano": r["ano"],
                "mes_num": r["mes_num"],
                "mes": r["mes"],
                "competencia": r["competencia"],
                "dimensao": dimensao,
                "indicador": indicador,
                "valor_pontos": val,
                "zona_confianca": "Confiança (>= 50)" if val >= 50.0 else "Falta de Confiança (< 50)",
                "url_pdf": r.get("url_pdf", ""),
            })

    salvar_json(ARQUIVO_TABULAR_JSON, linhas_longas)
    salvar_csv(ARQUIVO_TABULAR_CSV, linhas_longas)

    print(
        f"[ICEI-FINDES] Concluído! "
        f"Série mensal: {len(linhas_mensais)} meses ({ARQUIVO_MENSAL_CSV}) | "
        f"Tabular longo: {len(linhas_longas)} linhas ({ARQUIVO_TABULAR_CSV})"
    )


def main():
    base_bruta = carregar_json(
        ARQUIVO_BRUTO,
        {
            "ultima_atualizacao": "",
            "url_pagina": URL_ICEI_FINDES,
            "edicoes": {},
        },
    )

    if MODO_EXECUCAO == "apenas_tabular":
        print(f"[MODO APENAS_TABULAR] Reprocessando tabelas a partir de {ARQUIVO_BRUTO}...")
        exportar_tabelas(base_bruta)
        return

    todas_edicoes = localizar_edicoes_icei()
    alvo_edicoes = filtrar_escopo_edicoes(todas_edicoes)
    print(f"[ICEI-FINDES] Modo={MODO_EXECUCAO} | Edições no escopo: {len(alvo_edicoes)}")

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
                print(f"   [AVISO] {ed['competencia']}: arquivo retornado não é PDF válido ({ed['url']}).")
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
