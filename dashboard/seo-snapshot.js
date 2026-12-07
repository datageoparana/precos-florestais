// Injeta no index.html, no build, um bloco estático com a média estadual do
// levantamento mais recente (public/data/detailed.json, regiao "Media Estado").
// Buscas como "preço da tonelada de eucalipto no paraná" mostravam o painel
// sem cliques: o Google via só o casco do React. O data-pipeline dispara o
// deploy a cada levantamento trimestral, então o bloco acompanha.
// Unidades são as do DERAL: tora em R$/m³, cavaco em R$/t. Nada é convertido.
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'

const DETAILED = fileURLToPath(new URL('./public/data/detailed.json', import.meta.url))
const MESES = ['janeiro', 'fevereiro', 'março', 'abril', 'maio', 'junho', 'julho', 'agosto', 'setembro', 'outubro', 'novembro', 'dezembro']
const GRUPOS = [
  ['Tora de eucalipto', ['< 14 cm', '14-18 cm', '18-25 cm', '25-35 cm', '> 35 cm'].map((d) => [`Toras Eucalipto ${d}`, d])],
  ['Tora de pinus', ['< 14 cm', '14-18 cm', '18-25 cm', '25-35 cm', '> 35 cm'].map((d) => [`Toras Pinus ${d}`, d])],
  ['Cavaco, lenha e outros', [
    ['Cavaco Limpo', 'Cavaco limpo'], ['Cavaco Sujo', 'Cavaco sujo'], ['Lenha', 'Lenha'],
    ['Toras Araucaria', 'Tora de araucária'], ['Resina Pinus', 'Resina de pinus'],
    ['Custos Colheita e Carregamento', 'Colheita e carregamento'],
  ]],
]
const brl = new Intl.NumberFormat('pt-BR', { style: 'currency', currency: 'BRL' })
const unidade = (u) => u.replace('R$/', '').replace('m3', 'm³')
const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' })[c])

export function summarize(records) {
  const periodo = records.map((r) => r.periodo).sort().at(-1)
  const media = new Map()
  for (const r of records) {
    if (r.periodo !== periodo || r.regiao !== 'Media Estado' || !(r.preco > 0)) continue
    const acc = media.get(r.produto) ?? { soma: 0, n: 0, unidade: r.unidade }
    acc.soma += r.preco
    acc.n += 1
    media.set(r.produto, acc)
  }
  const grupos = GRUPOS.map(([titulo, itens]) => [titulo, itens
    .filter(([produto]) => media.has(produto))
    .map(([produto, label]) => { const m = media.get(produto); return { label, preco: m.soma / m.n, unidade: unidade(m.unidade) } })])
    .filter(([, itens]) => itens.length)
  const anoMin = Math.min(...records.map((r) => r.ano))
  return { periodo, anoMin, grupos }
}

export function renderSnapshot({ periodo, anoMin, grupos }) {
  const [ano, mes] = periodo.split('-').map(Number)
  const linhas = grupos.map(([titulo, itens]) => `<li><span style="font-weight:600">${titulo}:</span> ${itens
    .map((i) => `<span style="white-space:nowrap">${esc(i.label)} <strong>${brl.format(i.preco)}</strong>/${i.unidade}</span>`)
    .join(' · ')}</li>`).join('')
  return `<section id="preco-madeira" aria-labelledby="preco-madeira-h" style="max-width:80rem;margin:0 auto;padding:12px 16px 4px;color:#14110c;font:13px/1.5 'IBM Plex Sans',system-ui,sans-serif">
<h2 id="preco-madeira-h" style="font-size:15px;font-weight:600;margin:0 0 4px">Preço da madeira no Paraná, DERAL/SEAB de ${MESES[mes - 1]} de ${ano}: média estadual de eucalipto, pinus, cavaco e lenha</h2>
<ul style="list-style:none;margin:0;padding:0">${linhas}</ul>
<p style="margin:4px 0 0;font-size:12px;opacity:.7">Fonte: levantamento trimestral de preços florestais do DERAL/SEAB, média do estado. Tora por m³ e cavaco por tonelada, nas unidades do DERAL; preços por região e a série desde ${anoMin} no painel abaixo.</p>
</section>`
}

export default function seoSnapshot() {
  return {
    name: 'seo-snapshot',
    transformIndexHtml(html) {
      const summary = summarize(JSON.parse(readFileSync(DETAILED, 'utf8')))
      if (summary.grupos.length < 2) throw new Error(`seo-snapshot: média estadual incompleta em ${summary.periodo}`)
      if (!html.includes('<div id="root"></div>')) throw new Error('seo-snapshot: <div id="root"></div> não encontrado')
      return html.replace('<div id="root"></div>', `${renderSnapshot(summary)}\n    <div id="root"></div>`)
    },
  }
}
