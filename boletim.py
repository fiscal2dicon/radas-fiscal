# -*- coding: utf-8 -*-
"""
BOLETIM DIÁRIO FISCAL E CONTÁBIL — GRUPO DICON
Departamento Fiscal e Tributário
==============================================
Roda depois do robô do Radar (radar_fiscal.py), sem nenhum custo (não usa
inteligência artificial paga). Pega as atualizações relevantes desde o boletim
anterior e gera:

    boletins/AAAA-MM-DD.html   página da edição (fica no site, com histórico)
    boletins/AAAA-MM-DD.pdf    versão para compartilhar
    boletins/AAAA-MM-DD.docx   versão editável (Word)
    boletins/indice.json       histórico usado na página "Todas as edições"

e envia por e-mail para a equipe (PDF + Word anexados).

Uso:
    python boletim.py            gera o boletim de hoje (se ainda não existir)
    python boletim.py --refazer  gera de novo o boletim de hoje
    python boletim.py --sem-email
"""

import argparse
import html
import json
import logging
import re
import smtplib
import ssl
import sys
import traceback
from datetime import date, datetime, timedelta
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from urllib.parse import quote

import radar_fiscal as rf

# ╔══════════════════════════════════════════════════════════════════╗
# ║                 CONFIGURAÇÕES — PODE EDITAR AQUI                 ║
# ╚══════════════════════════════════════════════════════════════════╝

PASTA = rf.PASTA
PASTA_BOLETINS = PASTA / "boletins"
ARQ_INDICE = PASTA_BOLETINS / "indice.json"

MAX_ITENS = 25               # máximo de atualizações por boletim (as mais importantes primeiro)
IMPACTOS_NO_BOLETIM = ("alto", "medio")   # inclua "baixo" para trazer também as de baixo impacto
DESTAQUES = 5                # quantas atualizações aparecem em "Destaques do dia"
DIAS_SEM_REPETIR = 30        # não repete notícia que já saiu em boletim nesse período
DIAS_ASSUNTO_REPETIDO = 10   # não repete o mesmo ASSUNTO (mesmo noticiado por outro veículo) por X dias
JANELA_MAX_DIAS = 4          # segunda-feira cobre desde a edição de sexta (no máximo 4 dias)
DIAS_CALENDARIO = 150        # calendário: vigências e prazos dos próximos X dias

NOME_DOCUMENTO = "Boletim Diário Fiscal e Contábil"
DEPARTAMENTO = "Departamento Fiscal e Tributário"
EMPRESA = "Grupo Dicon"

ASSUNTO_EMAIL = "Boletim diário"   # assunto do e-mail
MENSAGEM_EMAIL = (                 # texto de abertura do e-mail
    "Bom dia, equipe!\n\n"
    "Segue nosso Boletim Diário Fiscal e Contábil, com as principais atualizações legislativas e tributárias.\n\n"
    "Peço que todos verifiquem os assuntos relacionados às suas rotinas e sinalizem eventuais situações que "
    "possam impactar nossos clientes.\n\n"
    "Departamento Fiscal e Tributário – Grupo Dicon."
)

CATEGORIAS = ["Reforma Tributária", "Estadual", "Federal", "Municipal", "Internacional"]

log = rf.log
FUSO = rf.FUSO_BR
for _ruidoso in ("fontTools", "weasyprint", "PIL"):
    logging.getLogger(_ruidoso).setLevel(logging.WARNING)


# ╔══════════════════════════════════════════════════════════════════╗
# ║                 SELEÇÃO DAS ATUALIZAÇÕES DO DIA                  ║
# ╚══════════════════════════════════════════════════════════════════╝

def carregar_indice():
    try:
        return json.loads(ARQ_INDICE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {"edicoes": []}


def ler_dados_painel():
    """Notícias e itens fixados exatamente como estão no painel (index.html)."""
    texto = (PASTA / "index.html").read_text(encoding="utf-8")
    m = re.search(r"window\.RADAR_DADOS = (\{.*?\});\n</script>", texto, re.S)
    return json.loads(m.group(1)) if m else {"meta": {}, "noticias": []}


def inicio_janela(indice, agora):
    if indice["edicoes"]:
        ultima = datetime.fromisoformat(indice["edicoes"][0]["gerado_em"])
        return max(ultima - timedelta(hours=2), agora - timedelta(days=JANELA_MAX_DIAS))
    return agora - timedelta(days=1)


def categoria(n):
    if n.get("reforma"):
        return "Reforma Tributária"
    esf = n.get("esfera", "Federal")
    return esf if esf in CATEGORIAS else "Federal"


# ---------- Não repetir: mesmo assunto vira um item só ----------
TAGS_FORTES = {"Exclusão da ST", "Substituição Tributária", "Alíquota", "Ajuste SINIEF", "NCM", "Nova obrigação",
               "Vencimento", "IBS", "CBS", "Imposto Seletivo"}
RE_ATO = re.compile(r"(portaria|ajuste sinief|convenio icms|decreto|resolucao|instrucao normativa|lei complementar|"
                    r"resposta a consulta|rc)\s*(sre|cat|rfb|cgibs|n)?[\s.º°o]*(\d{1,5})")


def assinatura(n):
    t = rf.sem_acento(n.get("titulo", ""))
    palavras = {w for w in re.findall(r"[a-z]{4,}", t) if w not in rf.PALAVRAS_VAZIAS}
    numeros = {x for x in re.findall(r"\d+(?:[,.]\d+)?", t) if not re.fullmatch(r"(19|20)\d\d", x) and len(x) >= 2}
    atos = {f"{m.group(1)} {m.group(3)}" for m in RE_ATO.finditer(t)}
    return {"p": palavras, "num": numeros, "atos": atos, "uf": n.get("uf", ""),
            "tags": set(n.get("tags", [])) & TAGS_FORTES,
            "rc": "Resposta à Consulta" in n.get("tags", []) or bool(re.match(r"rc \d", t))}


def mesmo_assunto(a, b, estrito=False, mesmo_dia=True):
    """True quando duas notícias tratam do mesmo fato (mesmo ato, mesmos números ou texto muito parecido)."""
    if a["atos"] & b["atos"]:
        return True
    if a["atos"] and b["atos"]:
        return False                                    # citam atos diferentes: assuntos diferentes
    uniao = len(a["p"] | b["p"]) or 1
    jac = len(a["p"] & b["p"]) / uniao
    if estrito:
        return jac >= 0.6                               # comparação com fixados: só texto quase idêntico
    if jac >= 0.35:
        return True
    if a["rc"] != b["rc"]:
        return False                                    # resposta à consulta ≠ notícia de ato novo
    mesmo_lugar = a["uf"] == b["uf"]
    tags = a["tags"] & b["tags"]
    if mesmo_lugar and tags and a["num"] & b["num"]:
        return True
    if not mesmo_dia:
        return False                                    # entre dias diferentes, só mesmo ato/números/texto
    if mesmo_lugar and a["uf"] and "Exclusão da ST" in tags:
        return True                                     # exclusões da ST do mesmo estado no mesmo período
    return mesmo_lugar and len(tags) >= 2 and jac >= 0.2


def agrupar_repetidas(itens):
    """Junta notícias do mesmo assunto num item só; as outras viram 'Também sobre o tema'."""
    grupos = []
    for n in itens:                                     # já vem do mais importante para o menos
        sig = assinatura(n)
        alvo = next((g for g in grupos if mesmo_assunto(g["sig"], sig)), None)
        if alvo:
            rep = alvo["item"]
            rep.setdefault("relacionadas", []).append({"titulo": n["titulo"], "fonte": n["fonte"], "link": n["link"]})
            rep["n_fontes"] = (rep.get("n_fontes") or len(rep.get("outras_fontes", [])) + 1) + \
                (n.get("n_fontes") or len(n.get("outras_fontes", [])) + 1)
            alvo["links"].append(n["link"])
            alvo["sig"]["p"] |= sig["p"]; alvo["sig"]["num"] |= sig["num"]; alvo["sig"]["atos"] |= sig["atos"]
        else:
            grupos.append({"item": dict(n), "sig": sig, "links": [n["link"]]})
    for g in grupos:
        g["item"]["links_grupo"] = g["links"]
    return [g["item"] for g in grupos]


def ja_publicado(sig, recentes, fixos):
    return (any(mesmo_assunto(sig, r, mesmo_dia=False) for r in recentes)
            or any(mesmo_assunto(sig, f, estrito=True) for f in fixos))


def selecionar(noticias, indice, agora, hoje_iso, fixados=()):
    inicio = inicio_janela(indice, agora)
    limite = (agora - timedelta(days=DIAS_SEM_REPETIR)).date().isoformat()
    vistos = {l for e in indice["edicoes"] if limite <= e["data"] != hoje_iso for l in e.get("links", [])}
    # assuntos publicados nos últimos dias (não voltam no boletim só porque outro veículo noticiou)
    limite_recentes = (agora - timedelta(days=DIAS_ASSUNTO_REPETIDO)).date().isoformat()
    recentes = [assinatura(i) for e in indice["edicoes"] if limite_recentes <= e["data"] != hoje_iso
                for i in e.get("itens", []) if i.get("titulo")]
    fixos = [assinatura(f) for f in fixados]            # o que já está fixado no topo não se repete na lista
    itens = []
    for n in noticias:
        if n.get("fixo") or not n.get("link") or n.get("impacto") not in IMPACTOS_NO_BOLETIM:
            continue
        if n["link"] in vistos or {o.get("link") for o in n.get("outras_fontes", [])} & vistos:
            continue
        try:
            if datetime.fromisoformat(n["data"]) < inicio:
                continue
        except ValueError:
            continue
        if ja_publicado(assinatura(n), recentes, fixos):
            continue
        itens.append(n)
    ordem = {"alto": 0, "medio": 1, "baixo": 2}
    itens.sort(key=lambda n: (ordem.get(n["impacto"], 3), -n.get("pontos", 0), n["data"]))
    return agrupar_repetidas(itens)[:MAX_ITENS], inicio


def montar_calendario(fixos, hoje):
    """Vigências e prazos dos atos fixados e da faixa 'Entram em vigor em breve' do painel."""
    itens = []
    for n in fixos:
        if not n.get("vigencia"):
            continue
        try:
            d = date.fromisoformat(n["vigencia"])
        except ValueError:
            continue
        if hoje <= d <= hoje + timedelta(days=DIAS_CALENDARIO):
            itens.append({"data": d.isoformat(), "titulo": n["titulo"], "providencia": n.get("porque", ""),
                          "link": n.get("link", ""), "uf": n.get("uf", "")})
    return sorted(itens, key=lambda x: x["data"])


# ╔══════════════════════════════════════════════════════════════════╗
# ║                 PÁGINA HTML (site e base do PDF)                 ║
# ╚══════════════════════════════════════════════════════════════════╝

COR = {"alto": "#D7263D", "medio": "#E8A33D", "baixo": "#2E9E7A"}
NOME_IMP = {"alto": "ALTO IMPACTO", "medio": "MÉDIO IMPACTO", "baixo": "BAIXO IMPACTO"}
MESES_EXT = ["janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho", "agosto", "setembro", "outubro",
             "novembro", "dezembro"]
DIAS_EXT = ["segunda-feira", "terça-feira", "quarta-feira", "quinta-feira", "sexta-feira", "sábado", "domingo"]


def data_extenso(d):
    return f"{DIAS_EXT[d.weekday()]}, {d.day} de {MESES_EXT[d.month - 1]} de {d.year}"


def br(iso):
    try:
        return date.fromisoformat(iso[:10]).strftime("%d/%m/%Y")
    except ValueError:
        return iso


def e(t):
    return html.escape(str(t or ""))


def linha_fonte(n):
    extra = len(n.get("outras_fontes", []))
    total = (n.get("n_fontes") or extra + 1) - 1
    return f"{n['fonte']}" + (f" (+{total} veículo{'s' if total > 1 else ''})" if total > 0 else "")


def bloco_item(n, num):
    tags = "".join(f"<span>{e(t)}</span>" for t in n.get("tags", [])[:5])
    local = n.get("esfera", "") + (f" · {n['uf']}" if n.get("uf") else "")
    vig = f'<div class="vig">Vigência: <b>{br(n["vigencia"])}</b></div>' if n.get("vigencia") else ""
    return f"""
<article class="item" id="item-{num}" style="--cor:{COR.get(n['impacto'], '#777')}">
  <div class="item-top"><span class="prio">{NOME_IMP.get(n['impacto'], '')}</span><span class="status">{e(local)}</span>
    <span class="fonte">{e(linha_fonte(n))}</span><span class="quando">{br(n['data'])}</span></div>
  <h3><span class="num">{num}</span>{e(n['titulo'])}</h3>
  {f'<p class="resumo">{e(n["resumo"])}</p>' if n.get('resumo') else ''}
  {f'<div class="porque"><b>Por que importa:</b> {e(n["porque"])}</div>' if n.get('porque') else ''}
  {vig}
  {relacionadas_html(n)}
  <div class="rodape-item"><div class="chips">{tags}</div><a href="{e(n['link'])}">Ler na fonte ↗</a></div>
</article>"""


def relacionadas_html(n):
    rel = n.get("relacionadas") or []
    if not rel:
        return ""
    return ('<div class="rel"><b>Também sobre o tema:</b><ul>' + "".join(
        f'<li><a href="{e(r["link"])}">{e(r["titulo"])}</a> <span>({e(r["fonte"])})</span></li>' for r in rel[:6])
        + "</ul></div>")


def bloco_fixo(n):
    if n.get("vigencia"):
        dias = (date.fromisoformat(n["vigencia"]) - datetime.now(FUSO).date()).days
        caixa = (f"<b>{dias}</b><small>dias p/ vigorar</small>" if dias > 0
                 else f"<small>em vigor desde</small><b>{br(n['vigencia'])[:5]}</b>")
    else:
        caixa = "<b>📌</b><small>fixado</small>"
    return f"""<div class="fixo"><div class="caixa">{caixa}</div><div><h4>{e(n['titulo'])}</h4>
{f'<p>{e(n["resumo"])}</p>' if n.get('resumo') else ''}{f'<p class="oq"><b>O que observar:</b> {e(n["porque"])}</p>' if n.get('porque') else ''}
{f'<a href="{e(n["link"])}">Abrir o ato ↗</a>' if n.get('link') and n.get('link') != n.get('issue') else ''}</div></div>"""


CSS_BOLETIM = """
@page { size: A4; margin: 16mm 14mm 18mm 14mm;
  @bottom-left { content: "Grupo Dicon · Departamento Fiscal e Tributário — uso interno"; font-size: 8pt; color: #6B7099; font-family: Inter, "DejaVu Sans", Arial, sans-serif; }
  @bottom-right { content: "Página " counter(page) " de " counter(pages); font-size: 8pt; color: #6B7099; font-family: Inter, "DejaVu Sans", Arial, sans-serif; } }
:root { --navy:#121854; --blue:#2737CF; --texto:#1B2050; --suave:#5B6290; --linha:#DDE1F2; --fundo:#F3F5FC; }
* { box-sizing: border-box; }
body { font-family: Inter, "Segoe UI", "DejaVu Sans", Arial, sans-serif; color: var(--texto); margin: 0; background: var(--fundo); font-size: 10.5pt; line-height: 1.45; }
.folha { max-width: 920px; margin: 0 auto; background: #fff; }
.capa { background: linear-gradient(120deg, #121854 0%, #1d2a9e 60%, #2737CF 100%); color: #fff; padding: 26px 30px 22px; }
.capa-top { display: flex; align-items: center; gap: 18px; }
.capa .logo { background: #fff; border-radius: 10px; padding: 6px 12px; height: 54px; display: flex; align-items: center; }
.capa .logo img { height: 42px; }
.capa h1 { font-size: 21pt; margin: 18px 0 4px; letter-spacing: -0.3px; line-height: 1.15; }
.capa .sub { color: #C9CFFF; font-size: 10pt; }
.capa .depto { margin-left: auto; text-align: right; font-size: 9pt; color: #C9CFFF; letter-spacing: .08em; text-transform: uppercase; }
.numeros { display: flex; gap: 10px; margin-top: 16px; }
.numeros div { flex: 1; background: rgba(255,255,255,.12); border: 1px solid rgba(255,255,255,.22); border-radius: 10px; padding: 8px 10px; }
.numeros b { display: block; font-size: 17pt; }
.numeros span { font-size: 8.5pt; color: #DCE0FF; }
main { padding: 22px 30px 26px; }
h2 { color: var(--navy); font-size: 13.5pt; border-bottom: 3px solid var(--blue); padding-bottom: 5px; margin: 26px 0 12px; page-break-after: avoid; }
h2 .ic { display: inline-block; background: var(--blue); color: #fff; border-radius: 6px; padding: 0 8px; margin-right: 8px; font-size: 11pt; }
.destaque { display: flex; gap: 10px; padding: 9px 0; border-bottom: 1px dashed var(--linha); page-break-inside: avoid; }
.prio { background: var(--cor); color: #fff; font-weight: 700; font-size: 7.5pt; padding: 2px 7px; border-radius: 4px; white-space: nowrap; align-self: flex-start; letter-spacing: .03em; }
.destaque b a { color: var(--navy); text-decoration: none; }
.destaque small { display: block; color: var(--suave); font-size: 8.5pt; margin-top: 2px; }
.cat { margin-top: 18px; color: var(--blue); font-size: 11.5pt; text-transform: uppercase; letter-spacing: .05em; font-weight: 700; page-break-after: avoid; }
.sem { color: var(--suave); font-style: italic; margin: 4px 0 8px; }
.item { border: 1px solid var(--linha); border-left: 5px solid var(--cor); border-radius: 8px; padding: 10px 14px; margin: 8px 0 12px; page-break-inside: avoid; }
.item-top { display: flex; gap: 6px; align-items: center; flex-wrap: wrap; font-size: 8pt; }
.item .status { border: 1px solid var(--linha); color: var(--suave); padding: 1px 7px; border-radius: 4px; font-weight: 700; }
.item .fonte { font-weight: 700; color: var(--suave); }
.item .quando { margin-left: auto; color: var(--suave); }
.item h3 { font-size: 11.5pt; margin: 7px 0 5px; color: var(--navy); line-height: 1.3; }
.num { display: inline-block; min-width: 22px; height: 22px; line-height: 22px; text-align: center; background: var(--navy); color: #fff; border-radius: 50%; font-size: 9pt; margin-right: 8px; }
.resumo { margin: 0 0 6px; color: #343a6b; }
.porque { background: #EEF1FF; border: 1px solid #D5DBFF; border-radius: 6px; padding: 6px 9px; font-size: 9.5pt; }
.porque b { color: var(--blue); }
.vig { margin-top: 6px; font-size: 9.3pt; color: #8E2A1F; }
.rel { margin-top: 6px; font-size: 8.8pt; color: var(--suave); }
.rel ul { margin: 2px 0 0 16px; padding: 0; } .rel li { margin: 1px 0; } .rel a { color: var(--texto); }
.rodape-item { display: flex; gap: 10px; align-items: center; justify-content: space-between; margin-top: 7px; }
.rodape-item a { color: var(--blue); font-weight: 700; font-size: 9pt; white-space: nowrap; }
.chips span { display: inline-block; font-size: 8pt; background: var(--fundo); border: 1px solid var(--linha); border-radius: 12px; padding: 1px 8px; margin: 2px 3px 0 0; }
.fixo { display: flex; gap: 12px; padding: 10px 0; border-bottom: 1px dashed var(--linha); page-break-inside: avoid; }
.fixo .caixa { min-width: 86px; text-align: center; border: 1px solid var(--linha); border-radius: 8px; padding: 6px; align-self: flex-start; }
.fixo .caixa b { display: block; font-size: 15pt; color: var(--blue); }
.fixo .caixa small { display: block; font-size: 7.5pt; color: var(--suave); text-transform: uppercase; }
.fixo h4 { margin: 0 0 3px; color: var(--navy); font-size: 10.5pt; }
.fixo p { margin: 0 0 3px; font-size: 9.5pt; }
.fixo .oq { color: #343a6b; }
.fixo a { color: var(--blue); font-weight: 700; font-size: 9pt; }
table.cal { width: 100%; border-collapse: collapse; font-size: 9pt; }
table.cal th { background: var(--navy); color: #fff; text-align: left; padding: 6px; }
table.cal td { border-bottom: 1px solid var(--linha); padding: 6px; vertical-align: top; }
table.cal tr { page-break-inside: avoid; }
table.cal a { color: var(--blue); }
.dias { font-weight: 700; color: var(--blue); white-space: nowrap; }
.tabela-rolagem { overflow-x: auto; }
.aviso-final { margin-top: 22px; font-size: 8.5pt; color: var(--suave); border-top: 1px solid var(--linha); padding-top: 10px; }
.nav { display: flex; gap: 8px; flex-wrap: wrap; padding: 12px 30px; background: #fff; border-bottom: 1px solid var(--linha); position: sticky; top: 0; z-index: 5; }
.nav a { text-decoration: none; font-weight: 700; font-size: 10pt; color: var(--navy); border: 1px solid var(--linha); border-radius: 8px; padding: 6px 12px; }
.nav a.prim { background: var(--blue); color: #fff; border-color: var(--blue); }
.nav .esp { flex: 1; }
.item, .fixo, .porque, .destaque { overflow-wrap: anywhere; }
@media screen { body { padding: 0 0 30px; } .folha { box-shadow: 0 10px 40px rgba(18,24,84,.12); } }
@media (max-width: 640px) { .numeros, .capa-top { flex-direction: column; } .capa .depto { margin-left: 0; text-align: left; } main, .capa, .nav { padding-left: 16px; padding-right: 16px; } .capa h1 { font-size: 18pt; } .nav .esp { display: none; } .rodape-item { flex-direction: column; align-items: flex-start; } }
@media print { .nav { display: none; } body { background: #fff; } .folha { box-shadow: none; } }
"""


def link_ato(c):
    return f'<a href="{e(c["link"])}">ato ↗</a>' if c.get("link") else ""


def render_html(b, para_pdf=False):
    d = date.fromisoformat(b["data"])
    itens = b["itens"]
    logo = "../logo.png" if not para_pdf else (PASTA / "logo.png").as_uri()
    nav = ""
    if not para_pdf:
        ant = f'<a href="{e(b["anterior"])}.html">← Edição anterior</a>' if b.get("anterior") else ""
        nav = (f'<div class="nav"><a href="../index.html">◉ Radar Tributário</a><a href="index.html">☰ Todas as edições</a>'
               f'{ant}<span class="esp"></span><a class="prim" href="{e(b["data"])}.pdf">⬇ PDF</a>'
               f'<a href="{e(b["data"])}.docx">⬇ Word</a></div>')

    dest = "".join(bloco_item(itens[i], i + 1) for i in b["destaques"])
    if not dest:
        dest = '<p class="sem">Não foram identificadas atualizações relevantes no período.</p>'

    fixos = ""
    if b["fixados"]:
        fixos = ('<h2><span class="ic">📌</span>Fixados pela equipe e atos que entram em vigor em breve</h2>'
                 + "".join(bloco_fixo(n) for n in b["fixados"]))

    corpo = ""
    for cat in CATEGORIAS:
        do_cat = [(i, n) for i, n in enumerate(itens) if categoria(n) == cat and i not in b["destaques"]]
        if not do_cat:
            continue
        corpo += f'<div class="cat">{e(cat)}</div>' + "".join(bloco_item(n, i + 1) for i, n in do_cat)
    if not corpo:
        corpo = '<p class="sem">Sem outras atualizações no período.</p>'

    linhas = ""
    for c in b["calendario"]:
        dias = (date.fromisoformat(c["data"]) - d).days
        quando = "hoje" if dias == 0 else ("amanhã" if dias == 1 else f"em {dias} dias")
        linhas += (f'<tr><td><b>{br(c["data"])}</b><br><span class="dias">{quando}</span></td>'
                   f'<td>{e(c["titulo"])}{" (" + e(c["uf"]) + ")" if c.get("uf") else ""}</td><td>{e(c["providencia"])}</td>'
                   f'<td>{link_ato(c)}</td></tr>')
    cal = (f'<div class="tabela-rolagem"><table class="cal"><tr><th style="width:14%">Vigência / prazo</th><th>Mudança</th>'
           f'<th style="width:38%">O que observar</th><th style="width:7%"></th></tr>{linhas}</table></div>'
           if linhas else '<p class="sem">Nenhuma vigência ou prazo cadastrado para os próximos meses.</p>')

    n_alto = sum(n["impacto"] == "alto" for n in itens)
    return f"""<!doctype html><html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{NOME_DOCUMENTO} — {d.strftime('%d/%m/%Y')}</title>
<link rel="icon" href="../logo-icone.png"><style>{CSS_BOLETIM}</style></head><body>
{nav}<div class="folha">
<header class="capa"><div class="capa-top"><div class="logo"><img src="{logo}" alt="Grupo Dicon"></div>
<div class="depto">{DEPARTAMENTO}<br>{EMPRESA}</div></div>
<h1>{NOME_DOCUMENTO}</h1>
<div class="sub">{data_extenso(d).capitalize()} · período: {br(b['janela_inicio'])} a {br(b['data'])}</div>
<div class="numeros"><div><b>{len(itens)}</b><span>atualizações</span></div><div><b>{n_alto}</b><span>alto impacto</span></div>
<div><b>{len(b['fixados'])}</b><span>fixados / vigências</span></div><div><b>{len(b['calendario'])}</b><span>datas no calendário</span></div></div></header>
<main>
<h2><span class="ic">★</span>Destaques do dia</h2>{dest}
{fixos}
<h2><span class="ic">≡</span>Demais atualizações</h2>{corpo}
<h2><span class="ic">📅</span>Calendário de vigências e prazos</h2>{cal}
<div class="aviso-final">Resumos automáticos das fontes monitoradas pelo Radar Tributário (Receita Federal, PGFN, Ministério da Fazenda, CONFAZ, Diário Oficial, SEFAZ, Câmara, Senado, CFC e portais especializados). Antes de aplicar qualquer mudança em clientes ou sistemas, confira o texto oficial pelo link de cada item. Documento de uso interno do {DEPARTAMENTO} do {EMPRESA}.</div>
</main></div></body></html>"""


# ╔══════════════════════════════════════════════════════════════════╗
# ║                              WORD                                ║
# ╚══════════════════════════════════════════════════════════════════╝

def gerar_docx(b, destino):
    from docx import Document
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Cm, Pt, RGBColor

    NAVY, AZUL, SUAVE = RGBColor(0x12, 0x18, 0x54), RGBColor(0x27, 0x37, 0xCF), RGBColor(0x5B, 0x62, 0x90)
    COR_RGB = {"alto": RGBColor(0xD7, 0x26, 0x3D), "medio": RGBColor(0xC2, 0x84, 0x1F), "baixo": RGBColor(0x2E, 0x9E, 0x7A)}

    def sombrear(celula, cor):
        tcpr = celula._tc.get_or_add_tcPr()
        shd = OxmlElement("w:shd")
        shd.set(qn("w:val"), "clear"); shd.set(qn("w:color"), "auto"); shd.set(qn("w:fill"), cor)
        tcpr.append(shd)

    doc = Document()
    for s in doc.sections:
        s.top_margin = s.bottom_margin = s.left_margin = s.right_margin = Cm(1.8)
        rod = s.footer.paragraphs[0]
        rod.text = f"{EMPRESA} · {DEPARTAMENTO} — uso interno"
        rod.runs[0].font.size = Pt(8); rod.runs[0].font.color.rgb = SUAVE
    doc.styles["Normal"].font.name = "Calibri"
    doc.styles["Normal"].font.size = Pt(10)

    def titulo(texto, nivel=1):
        p = doc.add_paragraph()
        r = p.add_run(texto); r.bold = True
        r.font.size = Pt(14 if nivel == 1 else 11.5)
        r.font.color.rgb = NAVY if nivel == 1 else AZUL
        p.paragraph_format.space_before = Pt(14 if nivel == 1 else 8)
        p.paragraph_format.space_after = Pt(4)

    def par(texto, negrito=None, tam=10, cor=None):
        p = doc.add_paragraph()
        if negrito:
            r = p.add_run(negrito); r.bold = True; r.font.size = Pt(tam)
            if cor:
                r.font.color.rgb = cor
        r = p.add_run(texto or ""); r.font.size = Pt(tam)
        if cor and not negrito:
            r.font.color.rgb = cor
        p.paragraph_format.space_after = Pt(2)
        return p

    d = date.fromisoformat(b["data"])
    if (PASTA / "logo.png").exists():
        doc.add_picture(str(PASTA / "logo.png"), width=Cm(5))
    p = doc.add_paragraph(); r = p.add_run(NOME_DOCUMENTO); r.bold = True; r.font.size = Pt(20); r.font.color.rgb = NAVY
    par(f"{data_extenso(d).capitalize()} · {DEPARTAMENTO} · {EMPRESA}", cor=SUAVE)
    par(f"Período: {br(b['janela_inicio'])} a {br(b['data'])} · {len(b['itens'])} atualização(ões)", tam=9, cor=SUAVE)

    def item_docx(i, n):
        p = doc.add_paragraph()
        r = p.add_run(f"{i + 1}. {n['titulo']}"); r.bold = True; r.font.size = Pt(10.5); r.font.color.rgb = NAVY
        p.paragraph_format.space_before = Pt(6); p.paragraph_format.space_after = Pt(1)
        local = n.get("esfera", "") + (f" · {n['uf']}" if n.get("uf") else "")
        par(f"{NOME_IMP[n['impacto']]} · {local} · {linha_fonte(n)} · {br(n['data'])}", tam=8.5,
            cor=COR_RGB.get(n["impacto"], SUAVE))
        if n.get("resumo"):
            par(n["resumo"], tam=9.5)
        if n.get("porque"):
            par(n["porque"], negrito="Por que importa: ", tam=9.5)
        if n.get("vigencia"):
            par(br(n["vigencia"]), negrito="Vigência: ", tam=9.5)
        for rel in (n.get("relacionadas") or [])[:6]:
            par(f"{rel['titulo']} ({rel['fonte']})", negrito="Também sobre o tema: ", tam=8.5, cor=SUAVE)
        par(f"{', '.join(n.get('tags', [])[:5])} · {n['link']}", tam=8, cor=SUAVE)

    titulo("Destaques do dia")
    if not b["destaques"]:
        par("Não foram identificadas atualizações relevantes no período.", cor=SUAVE)
    for i in b["destaques"]:
        item_docx(i, b["itens"][i])

    if b["fixados"]:
        titulo("Fixados pela equipe e atos que entram em vigor em breve")
        for n in b["fixados"]:
            quando = f" — vigência {br(n['vigencia'])}" if n.get("vigencia") else ""
            par(f"{n['titulo']}{quando}", negrito="📌 ")
            if n.get("porque"):
                par(n["porque"], negrito="O que observar: ", tam=9)
            if n.get("link"):
                par(n["link"], tam=8, cor=SUAVE)

    titulo("Demais atualizações")
    restantes = [(i, n) for i, n in enumerate(b["itens"]) if i not in b["destaques"]]
    if not restantes:
        par("Sem outras atualizações no período.", cor=SUAVE)
    for cat in CATEGORIAS:
        do_cat = [(i, n) for i, n in restantes if categoria(n) == cat]
        if not do_cat:
            continue
        titulo(cat, 2)
        for i, n in do_cat:
            item_docx(i, n)

    titulo("Calendário de vigências e prazos")
    if not b["calendario"]:
        par("Nenhuma vigência ou prazo cadastrado para os próximos meses.", cor=SUAVE)
    else:
        t = doc.add_table(rows=1, cols=3)
        t.style = "Table Grid"
        for j, cab in enumerate(["Vigência / prazo", "Mudança", "O que observar"]):
            t.rows[0].cells[j].text = cab
            sombrear(t.rows[0].cells[j], "121854")
            for run in t.rows[0].cells[j].paragraphs[0].runs:
                run.bold = True; run.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF); run.font.size = Pt(9)
        for c in b["calendario"]:
            cel = t.add_row().cells
            for j, v in enumerate([br(c["data"]), c["titulo"], c["providencia"]]):
                cel[j].text = v or ""
                for run in cel[j].paragraphs[0].runs:
                    run.font.size = Pt(8.5)
    par("Resumos automáticos das fontes monitoradas pelo Radar Tributário. Antes de aplicar qualquer mudança em "
        "clientes ou sistemas, confira o texto oficial pelo link de cada item.", tam=8, cor=SUAVE)
    doc.save(destino)


def gerar_pdf(b, destino):
    from weasyprint import HTML
    HTML(string=render_html(b, para_pdf=True), base_url=str(PASTA)).write_pdf(str(destino))


# ╔══════════════════════════════════════════════════════════════════╗
# ║                   HISTÓRICO (Todas as edições)                   ║
# ╚══════════════════════════════════════════════════════════════════╝

def link_site():
    if rf.LINK_DO_PAINEL:
        return rf.LINK_DO_PAINEL.rstrip("/") + "/"
    repo = __import__("os").getenv("GITHUB_REPOSITORY", "")
    if "/" in repo:
        dono, nome = repo.split("/", 1)
        return f"https://{dono}.github.io/{nome}/"
    return ""


def registrar_no_indice(indice, b):
    resumo = {
        "data": b["data"], "gerado_em": b["gerado_em"], "n_itens": len(b["itens"]),
        "n_alto": sum(n["impacto"] == "alto" for n in b["itens"]),
        "itens": [{"titulo": n["titulo"], "impacto": n["impacto"], "categoria": categoria(n), "uf": n.get("uf", ""),
                   "tags": n.get("tags", [])} for n in b["itens"]] +
                 [{"titulo": r["titulo"], "impacto": n["impacto"], "categoria": categoria(n), "uf": n.get("uf", ""),
                   "tags": n.get("tags", []), "relacionada": True} for n in b["itens"] for r in n.get("relacionadas", [])],
        "links": [l for n in b["itens"] for l in n.get("links_grupo", [n["link"]])],
        "busca": rf.sem_acento(" ".join(n["titulo"] + " " + n.get("resumo", "") + " " + " ".join(n.get("tags", []))
                                        for n in b["itens"]))[:8000],
    }
    indice["edicoes"] = [x for x in indice["edicoes"] if x["data"] != b["data"]]
    indice["edicoes"].append(resumo)
    indice["edicoes"].sort(key=lambda x: x["data"], reverse=True)
    indice["edicoes"] = indice["edicoes"][:400]
    ARQ_INDICE.write_text(json.dumps(indice, ensure_ascii=False, indent=1), encoding="utf-8")


PAGINA_HOJE = r"""<!doctype html><html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Boletim diário · Grupo Dicon</title>
<meta http-equiv="cache-control" content="no-cache"><link rel="icon" href="../logo-icone.png">
<style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:#121854;color:#FCFCFC;font-family:Inter,Arial,sans-serif;text-align:center}
a{color:#FCFCFC;background:#2737CF;padding:12px 20px;border-radius:8px;text-decoration:none;font-weight:700;display:inline-block;margin-top:14px}
p{color:#C9CFFF}</style></head><body><div><h1 style="font-size:22px">Boletim diário</h1>
<p id="msg">Abrindo a edição mais recente…</p><a id="ir" href="index.html">Ver todas as edições</a></div>
<script>
fetch("indice.json?t="+Date.now(),{cache:"no-store"}).then(r=>r.json()).then(d=>{
  const ed=(d.edicoes||[]).map(x=>x.data).sort().pop();
  if(ed){location.replace(ed+".html");}
  else{document.getElementById("msg").textContent="Ainda não há boletim publicado.";}
}).catch(()=>{document.getElementById("msg").textContent="Não consegui abrir a edição de hoje.";});
</script></body></html>"""


PAGINA_ARQUIVO = r"""<!doctype html><html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Boletins Fiscais · Grupo Dicon</title><link rel="icon" href="../logo-icone.png">
<style>
:root{--blue:#2737CF;--fundo:#F3F5FC;--linha:#DDE1F2;--suave:#5B6290;--texto:#1B2050;--caixa:#fff}
@media (prefers-color-scheme: dark){:root:not([data-theme="light"]){--fundo:#070B2C;--linha:rgba(120,135,255,.25);--suave:#A9B1E6;--texto:#FCFCFC;--caixa:rgba(255,255,255,.04)}}
*{box-sizing:border-box}body{margin:0;font-family:Inter,"Segoe UI",Arial,sans-serif;background:var(--fundo);color:var(--texto)}
header{background:linear-gradient(120deg,#121854,#2737CF);color:#fff;padding:18px 24px;display:flex;gap:16px;align-items:center;flex-wrap:wrap}
header .logo{background:#fff;border-radius:10px;padding:5px 10px;height:46px;display:flex;align-items:center}header .logo img{height:36px}
header h1{font-size:20px;margin:0}header small{display:block;color:#C9CFFF;font-size:12px;letter-spacing:.1em;text-transform:uppercase}
header a{margin-left:auto;color:#fff;text-decoration:none;border:1px solid rgba(255,255,255,.35);padding:7px 12px;border-radius:8px;font-weight:700;font-size:13px}
main{max-width:900px;margin:0 auto;padding:20px 16px 50px}
.caixa{background:var(--caixa);border:1px solid var(--linha);border-radius:14px;padding:16px}
input{width:100%;padding:10px 12px;border-radius:10px;border:1px solid var(--linha);font-size:14px;background:transparent;color:var(--texto)}
.ed{border-bottom:1px dashed var(--linha);padding:12px 0}.ed:last-child{border:0}
.ed h3{margin:0 0 4px;font-size:16px}.ed h3 a{color:var(--blue);text-decoration:none}
@media (prefers-color-scheme: dark){.ed h3 a{color:#8C97FF}}
.ed ul{margin:6px 0 0 18px;padding:0;font-size:13px;color:var(--suave)}
.tags{display:flex;gap:6px;flex-wrap:wrap;margin-top:6px}.tags span,.tags a{font-size:11px;font-weight:700;padding:2px 8px;border-radius:6px;border:1px solid var(--linha);color:var(--suave);text-decoration:none}
.alto{background:#D7263D;color:#fff!important;border:0!important}.vazio{color:var(--suave);font-size:13px}
</style></head><body>
<header><div class="logo"><img src="../logo.png" alt="Grupo Dicon"></div><div><small>Departamento Fiscal e Tributário</small><h1>Boletim Diário Fiscal e Contábil · edições</h1></div><a href="../index.html">◉ Voltar ao Radar</a></header>
<main><section class="caixa"><input id="q" placeholder="Pesquisar por assunto, legislação ou palavra-chave (ex.: ST, Ajuste SINIEF, CBS, NCM)">
<div id="lista" style="margin-top:8px"></div></section></main>
<script>
const semAc=s=>(s||"").toLowerCase().normalize("NFD").replace(/[̀-ͯ]/g,"");
const esc=s=>String(s||"").replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const br=iso=>iso.split("-").reverse().join("/");
let ED=[];
function render(){
  const q=semAc(document.getElementById("q").value.trim());
  ED.forEach(e=>{e.itens=(e.itens||[]).filter(i=>!i.relacionada);});
  const l=ED.filter(e=>!q||(e.busca||"").includes(q)||semAc((e.itens||[]).map(i=>i.titulo).join(" ")).includes(q));
  document.getElementById("lista").innerHTML=l.length?l.map(e=>`<div class="ed"><h3><a href="${e.data}.html">${br(e.data)}</a> · ${e.n_itens||0} atualização(ões)</h3>
   <div class="tags">${e.n_alto?`<span class="alto">${e.n_alto} de alto impacto</span>`:""}<a href="${e.data}.pdf">PDF</a><a href="${e.data}.docx">Word</a></div>
   <ul>${(e.itens||[]).slice(0,6).map(i=>`<li>${esc(i.titulo)}</li>`).join("")}</ul></div>`).join("")
   :'<p class="vazio">Nenhuma edição encontrada.</p>';
}
fetch("indice.json",{cache:"no-store"}).then(r=>r.json()).then(j=>{ED=j.edicoes||[];render();}).catch(()=>{document.getElementById("lista").innerHTML='<p class="vazio">Histórico indisponível.</p>';});
document.getElementById("q").oninput=render;
</script></body></html>"""


# ╔══════════════════════════════════════════════════════════════════╗
# ║                              E-MAIL                              ║
# ╚══════════════════════════════════════════════════════════════════╝

def _smtp_enviar(msg, destinos=None, copia=True):
    if not rf.EMAIL_SENHA or "@" not in rf.EMAIL_REMETENTE or not rf.EMAIL_DESTINOS:
        log.info("E-mail não configurado (remetente, senha ou destinatários). Boletim gerado, mas não enviado.")
        return False
    destinos = rf.enviar_smtp(msg, destinos, copia)
    log.info(f"E-mail enviado para: {', '.join(destinos)}")
    return True


def enviar_email_boletim(b, arq_pdf, arq_docx):
    d = date.fromisoformat(b["data"])
    base = link_site()
    link_ed = f"{base}boletins/{b['data']}.html" if base else ""
    dest = "".join(f"<li><b>[{NOME_IMP[b['itens'][i]['impacto']]}]</b> {e(b['itens'][i]['titulo'])}</li>"
                   for i in b["destaques"]) or "<li>Sem atualizações relevantes no período.</li>"
    corpo = f"""<div style="font-family:Arial,sans-serif;max-width:680px;margin:auto">
<div style="background:#121854;color:#fff;padding:20px 24px;border-radius:12px 12px 0 0">
<div style="font-size:12px;letter-spacing:2px;color:#AEB6EE">GRUPO DICON · {DEPARTAMENTO.upper()}</div>
<div style="font-size:20px;font-weight:700;margin-top:4px">{NOME_DOCUMENTO}</div>
<div style="font-size:13px;color:#C9CFFF;margin-top:4px">{data_extenso(d).capitalize()} · {len(b['itens'])} atualização(ões)</div></div>
<div style="padding:16px 24px;border:1px solid #E6E9F6;border-top:0;border-radius:0 0 12px 12px">
<p style="white-space:pre-wrap;color:#1B2050;font-size:14px;line-height:1.5">{e(MENSAGEM_EMAIL)}</p>
<p style="font-weight:700;color:#121854;margin-bottom:4px">Destaques do dia</p><ul style="color:#1B2050;margin-top:0">{dest}</ul>
<p style="margin:18px 0">
{f'<a href="{link_ed}" style="background:#2737CF;color:#fff;padding:11px 18px;border-radius:8px;text-decoration:none;font-weight:700">Abrir o boletim</a>' if link_ed else ''}</p>
<p style="font-size:12px;color:#5B6290">O boletim completo vai em anexo (PDF e Word){' e no botão acima' if link_ed else ''}.</p>
</div></div>"""
    msg = MIMEMultipart()
    msg["Subject"] = ASSUNTO_EMAIL
    msg["From"], msg["To"] = rf.EMAIL_REMETENTE, ", ".join(rf.EMAIL_DESTINOS)
    msg.attach(MIMEText(corpo, "html", "utf-8"))
    for arq, tipo in ((arq_pdf, "pdf"), (arq_docx, "vnd.openxmlformats-officedocument.wordprocessingml.document")):
        if arq and Path(arq).exists():
            parte = MIMEApplication(Path(arq).read_bytes(), _subtype=tipo)
            parte.add_header("Content-Disposition", "attachment",
                             filename=f"Boletim-Fiscal-{d.strftime('%d-%m-%Y')}{Path(arq).suffix}")
            msg.attach(parte)
    _smtp_enviar(msg)


def avisar_falha(erro_txt, hoje):
    try:
        msg = MIMEText(f"""<div style="font-family:Arial,sans-serif">
<h3 style="color:#D7263D">⚠️ O {NOME_DOCUMENTO} de {hoje.strftime('%d/%m/%Y')} não foi gerado</h3>
<p><b>Motivo registrado:</b></p><pre style="white-space:pre-wrap;background:#F3F5FC;padding:10px;border-radius:8px">{e(erro_txt[-2500:])}</pre>
<p><b>Para gerar de novo:</b> no GitHub, abra <b>Actions → Radar Tributário diário → Run workflow</b>, escolha
<b>boletim: refazer</b> e clique em <b>Run workflow</b>.</p></div>""", "html", "utf-8")
        msg["Subject"] = f"⚠️ Falha ao gerar o boletim de {hoje.strftime('%d/%m/%Y')}"
        msg["From"], msg["To"] = rf.EMAIL_REMETENTE, rf.EMAIL_REMETENTE
        _smtp_enviar(msg, [rf.EMAIL_REMETENTE], copia=False)   # aviso de falha só para quem envia, não para a equipe
    except Exception as ex:  # noqa: BLE001
        log.info(f"Também não consegui avisar a falha por e-mail: {ex}")


# ╔══════════════════════════════════════════════════════════════════╗
# ║                            EXECUÇÃO                              ║
# ╚══════════════════════════════════════════════════════════════════╝

def gerar(refazer=False, sem_email=False):
    agora = datetime.now(FUSO)
    hoje = agora.date()
    hoje_iso = hoje.isoformat()
    PASTA_BOLETINS.mkdir(exist_ok=True)
    arq_json = PASTA_BOLETINS / f"{hoje_iso}.json"
    if arq_json.exists() and not refazer:
        log.info(f"O boletim de {hoje.strftime('%d/%m/%Y')} já existe (não envio de novo). Use --refazer para gerar outra vez.")
        return
    indice = carregar_indice()
    dados = ler_dados_painel()
    fixados = [n for n in dados.get("noticias", []) if n.get("fixo")]
    fixados.sort(key=lambda n: (not n.get("manual"), n.get("vigencia") or "9999"))
    itens, inicio = selecionar(dados.get("noticias", []), indice, agora, hoje_iso, fixados)
    destaques = [i for i, n in enumerate(itens) if n["impacto"] == "alto"][:DESTAQUES] or list(range(min(3, len(itens))))
    anterior = next((x["data"] for x in indice["edicoes"] if x["data"] < hoje_iso), "")
    b = {"data": hoje_iso, "gerado_em": agora.isoformat(timespec="minutes"), "janela_inicio": inicio.isoformat(),
         "itens": itens, "destaques": destaques, "fixados": fixados,
         "calendario": montar_calendario(fixados, hoje), "anterior": anterior}

    arq_html, arq_pdf, arq_docx = (PASTA_BOLETINS / f"{hoje_iso}.{x}" for x in ("html", "pdf", "docx"))
    arq_html.write_text(render_html(b), encoding="utf-8")
    gerar_pdf(b, arq_pdf)
    gerar_docx(b, arq_docx)
    arq_json.write_text(json.dumps(b, ensure_ascii=False, indent=1), encoding="utf-8")
    registrar_no_indice(indice, b)
    (PASTA_BOLETINS / "index.html").write_text(PAGINA_ARQUIVO, encoding="utf-8")
    (PASTA_BOLETINS / "hoje.html").write_text(PAGINA_HOJE, encoding="utf-8")   # link fixo: sempre a última edição
    log.info(f"{NOME_DOCUMENTO} de {hoje.strftime('%d/%m/%Y')}: {len(itens)} atualização(ões), "
             f"{len(fixados)} fixado(s), {len(b['calendario'])} data(s) no calendário.")
    if not sem_email:
        enviar_email_boletim(b, arq_pdf, arq_docx)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=NOME_DOCUMENTO)
    ap.add_argument("--refazer", action="store_true", help="gera de novo o boletim de hoje")
    ap.add_argument("--sem-email", action="store_true", help="não envia o e-mail")
    args = ap.parse_args()
    try:
        gerar(refazer=args.refazer, sem_email=args.sem_email)
    except Exception:  # noqa: BLE001
        erro = traceback.format_exc()
        log.info("FALHA ao gerar o boletim:\n" + erro)
        PASTA_BOLETINS.mkdir(exist_ok=True)
        (PASTA_BOLETINS / "ultima_falha.txt").write_text(f"{datetime.now(FUSO):%d/%m/%Y %H:%M}\n{erro}", encoding="utf-8")
        if not args.sem_email:
            avisar_falha(erro, datetime.now(FUSO).date())
        sys.exit(1)
