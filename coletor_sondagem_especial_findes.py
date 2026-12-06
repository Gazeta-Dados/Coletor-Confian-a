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

# Modos: 'historico_completo' (padrão com checkpoint SHA-256), 'mensal', 'teste_rapido', 'apenas_tabular'
MODO_EXECUCAO = os.getenv("MODO_EXECUCAO", "historico_completo").strip().lower()
IGNORAR_CHECKPOINT = os.getenv("IGNORAR_CHECKPOINT", "false").lower() == "true"

AGORA = datetime.now()
ANO_ATUAL = AGORA.year
MES_ATUAL = AGORA.month

URL_SONDAGEM_ESPECIAL = "https://observatoriofindes.com.br/sondagem-especial/"

PASTA_DADOS = "dados"
os.makedirs(PASTA_DADOS, exist_ok=True)

ARQUIVO_BRUTO = os.path.join(PASTA_DADOS, "sondagem_especial_bruto.json")
ARQUIVO_EDICOES_JSON = os.path.join(PASTA_DADOS, "sondagem_especial_edicoes.json")
ARQUIVO_EDICOES_CSV = os.path.join(PASTA_DADOS, "sondagem_especial_edicoes.csv")
ARQUIVO_TABULAR_JSON = os.path.join(PASTA_DADOS, "sondagem_especial_tabular.json")
ARQUIVO_TABULAR_CSV = os.path.join(PASTA_DADOS, "sondagem_especial_tabular.csv")

HEADERS_HTTP = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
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


def anos_execucao_mensal():
    if MES_ATUAL <= 2:
        return {ANO_ATUAL - 1, ANO_ATUAL}
    return {ANO_ATUAL}


def localizar_edicoes_sondagem_especial():
    """Varre todas as abas de anos na página da Sondagem Especial (Observatório Findes)."""
    resp = requests.get(URL_SONDAGEM_ESPECIAL, headers=HEADERS_HTTP, timeout=45)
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
        full_url = urljoin(URL_SONDAGEM_ESPECIAL, href)
        if full_url in vistos or ".pdf" not in full_url.lower():
            continue

        titulo_link = limpar_texto(a.get_text(" ", strip=True))
        nome_arq = os.path.basename(full_url.split("?")[0])
        card_pai = a.find_parent(["article", "div", "li", "section"])
        texto_card = limpar_texto(card_pai.get_text(" ", strip=True)) if card_pai and len(card_pai.get_text()) < 300 else ""
        low_comb = normalizar_chave(f"{titulo_link} {texto_card} {nome_arq}")

        if any(k in low_comb for k in ("privacidade", "lgpd", "compliance", "ouvidoria")):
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
        mes_upload = int(m_upload.group(2)) if m_upload else 0

        m_ano_txt = re.search(r"\b(20\d{2})\b", f"{titulo_link} {texto_card} {nome_arq}")
        ano_txt = int(m_ano_txt.group(1)) if m_ano_txt else None

        ano = ano_painel or ano_txt or ano_upload or 0
        titulo_limpo = (
            titulo_link if len(titulo_link) >= 5
            else (texto_card or os.path.splitext(nome_arq)[0].replace("-", " ").replace("_", " "))
        )
        chave_id = f"{ano:04d}_{mes_upload:02d}_{gerar_slug(titulo_limpo)}"

        vistos.add(full_url)
        edicoes.append({
            "chave_id": chave_id,
            "ano": ano,
            "mes_publicacao": mes_upload or None,
            "titulo_tema": titulo_limpo,
            "arquivo": nome_arq,
            "url": full_url,
        })

    edicoes.sort(key=lambda x: (x["ano"], x["mes_publicacao"] or 0, x["titulo_tema"]), reverse=True)
    print(f"[SONDAGEM ESPECIAL] {len(edicoes)} edições temáticas localizadas em {URL_SONDAGEM_ESPECIAL}.")
    return edicoes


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
        raise RuntimeError("Instale 'pdfplumber' ou 'pypdf' para ler os PDFs da Sondagem Especial.")

    return paginas, tabelas


def construir_resumo_executivo(texto_completo, max_chars=900):
    sentencas = []
    for s in re.split(r"(?<=[.!?])\s+", limpar_texto(texto_completo)):
        s_limpa = limpar_texto(s)
        if len(s_limpa) < 45 or len(s_limpa) > 360:
            continue
        low = normalizar_chave(s_limpa)
        if low.startswith(("fonte:", "elaboracao:", "nota:", "grafico ", "tabela ", "acesse o nosso site", "gerencia ")):
            continue
        sentencas.append(s_limpa)

    if not sentencas:
        return ""

    selecionadas = []
    for s in sentencas:
        if re.search(r"\d+%|\d+[,.]\d", s) and s not in selecionadas:
            selecionadas.append(s)
        if len(" ".join(selecionadas)) >= max_chars:
            break

    if not selecionadas:
        selecionadas = sentencas[:3]

    resumo = " ".join(selecionadas)
    if len(resumo) > max_chars:
        resumo = resumo[:max_chars].rsplit(" ", 1)[0].rstrip(",;:") + "..."
    return resumo


def extrair_dados_edicao_especial(doc_pdf):
    texto_completo = "\n".join(p.get("texto", "") for p in doc_pdf.get("paginas", []))
    texto_limpo = limpar_texto(texto_completo)

    m_num_ed = re.search(r"(?:edi[çc][ãa]o|n[uú]mero|ano\s*\d+\s*[\-|–]\s*n[°º]?)\s*(\d+)", texto_limpo, flags=re.I)
    num_edicao = int(m_num_ed.group(1)) if m_num_ed else None

    amostra_total = None
    m_amostra = re.search(r"(?:perfil da amostra|amostra)[^:]*:\s*(\d+)\s*empresas", texto_limpo, flags=re.I)
    if m_amostra:
        amostra_total = int(m_amostra.group(1))

    m_per = re.search(r"per[ií]odo de coleta\s*:\s*([^.\n]{5,70})", texto_limpo, flags=re.I)
    periodo_coleta = limpar_texto(m_per.group(1)) if m_per else ""

    achados_pct = re.findall(r"(\d{1,3}(?:[,.]\d)?\s*%)", texto_limpo)
    pcts_unicos = []
    for a in achados_pct:
        a_l = limpar_texto(a)
        if a_l not in pcts_unicos:
            pcts_unicos.append(a_l)

    reg_edicao = {
        "fonte": "Sondagem Especial - Observatório Findes / CNI",
        "codigo_ibge": "32",
        "uf": "ES",
        "ano": doc_pdf.get("ano"),
        "mes_publicacao": doc_pdf.get("mes_publicacao"),
        "titulo_tema": doc_pdf.get("titulo_tema", ""),
        "numero_edicao": num_edicao,
        "amostra_total_empresas": amostra_total,
        "periodo_coleta": periodo_coleta,
        "total_paginas": doc_pdf.get("total_paginas", 0),
        "total_tabelas_extraidas": len(doc_pdf.get("tabelas", [])),
        "destaques_percentuais": "; ".join(pcts_unicos[:15]),
        "resumo_executivo": construir_resumo_executivo(texto_completo),
        "arquivo_origem": doc_pdf.get("arquivo", ""),
        "url_pdf": doc_pdf.get("url", ""),
    }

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
                    "ano": doc_pdf.get("ano"),
                    "mes_publicacao": doc_pdf.get("mes_publicacao"),
                    "titulo_tema": doc_pdf.get("titulo_tema", ""),
                    "pagina": tbl.get("pagina"),
                    "tabela_ordem": t_idx,
                    "indicador_ou_item": rotulo,
                    "coluna": col_nm,
                    "valor_bruto": limpar_texto(r[c_idx]),
                    "valor_numerico": v_num,
                    "url_pdf": doc_pdf.get("url", ""),
                })

    return reg_edicao, linhas_tabular


def exportar_tabelas(base_bruta):
    edicoes = base_bruta.get("edicoes", {})
    lista_edicoes = []
    lista_tabular = []

    for _, doc_pdf in sorted(
        edicoes.items(),
        key=lambda kv: (kv[1].get("ano") or 0, kv[1].get("mes_publicacao") or 0, kv[1].get("titulo_tema", "")),
        reverse=True,
    ):
        reg_ed, regs_tab = extrair_dados_edicao_especial(doc_pdf)
        lista_edicoes.append(reg_ed)
        lista_tabular.extend(regs_tab)

    salvar_json(ARQUIVO_EDICOES_JSON, lista_edicoes)
    salvar_csv(ARQUIVO_EDICOES_CSV, lista_edicoes)

    salvar_json(ARQUIVO_TABULAR_JSON, lista_tabular)
    salvar_csv(ARQUIVO_TABULAR_CSV, lista_tabular)

    print(
        f"[SONDAGEM ESPECIAL] Concluído! "
        f"Edições temáticas: {len(lista_edicoes)} ({ARQUIVO_EDICOES_CSV}) | "
        f"Dados tabulares: {len(lista_tabular)} linhas ({ARQUIVO_TABULAR_CSV})"
    )


def main():
    base_bruta = carregar_json(
        ARQUIVO_BRUTO,
        {
            "ultima_atualizacao": "",
            "url_pagina": URL_SONDAGEM_ESPECIAL,
            "edicoes": {},
        },
    )

    if MODO_EXECUCAO == "apenas_tabular":
        print(f"[MODO APENAS_TABULAR] Reprocessando tabelas a partir de {ARQUIVO_BRUTO}...")
        exportar_tabelas(base_bruta)
        return

    todas_edicoes = localizar_edicoes_sondagem_especial()
    alvo_edicoes = filtrar_escopo_edicoes(todas_edicoes)
    print(f"[SONDAGEM ESPECIAL] Modo={MODO_EXECUCAO} | Edições no escopo: {len(alvo_edicoes)}")

    edicoes_salvas = base_bruta.setdefault("edicoes", {})

    for ed in alvo_edicoes:
        chave = ed["chave_id"]
        ja_existe = chave in edicoes_salvas and edicoes_salvas[chave].get("paginas")
        if ja_existe and not IGNORAR_CHECKPOINT and (ed["ano"] or 0) < ANO_ATUAL:
            print(f"   -> [CHECKPOINT] Pulando [{ed['ano']}] {ed['titulo_tema']} (já coletado).")
            continue

        try:
            resp = requests.get(ed["url"], headers=HEADERS_HTTP, timeout=60)
            resp.raise_for_status()
            conteudo = resp.content
            if b"%PDF" not in conteudo[:1024]:
                print(f"   [AVISO] {ed['titulo_tema']}: arquivo não é PDF válido ({ed['url']}).")
                continue

            sha256 = hashlib.sha256(conteudo).hexdigest()
            if ja_existe and edicoes_salvas[chave].get("sha256") == sha256 and not IGNORAR_CHECKPOINT:
                print(f"   -> [SEM ALTERAÇÃO] [{ed['ano']}] {ed['titulo_tema']}.")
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
            print(f"   [OK] [{ed['ano']}] {ed['titulo_tema']} | {len(paginas)} págs, {len(tabelas)} tabelas.")

            base_bruta["ultima_atualizacao"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            salvar_json(ARQUIVO_BRUTO, base_bruta)
        except Exception as e:
            print(f"   [ERRO] {ed['titulo_tema']} ({ed['url']}): {e}")

    base_bruta["ultima_atualizacao"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    salvar_json(ARQUIVO_BRUTO, base_bruta)
    exportar_tabelas(base_bruta)


if __name__ == "__main__":
    main()
