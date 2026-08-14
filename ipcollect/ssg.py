"""SSG: 生成 **sitemap 索引 + 分片 sitemap + robots.txt**,供搜索引擎发现可被边缘 SSR 的落地页。

WASM 查询型站点(DuckDB-WASM 在浏览器里发 SQL)对爬虫几乎不可见。本项目的 SEO 方案改为:
**CF Pages Function(`_worker.js`)在边缘按 URL 同壳 SSR**——爬虫访问 `/<asn>` / `/asset/<key>` /
入口页(`/trace` `/probe` `/advanced`)时拿到含真实内容、本地化 `<head>` 的完整 HTML,JS 启动后
SPA 原地无缝接管(同 URL、同壳,非死胡同落地页)。

本模块只负责把「有哪些可抓取的 URL」写成 sitemap 让 Google 发现它们;真正的页面内容由 `_worker.js`
渲染(数据来自 `data/seo/*.json` + `meta.json`)。每条 URL 带 zh/en 的 `hreflang` 备选 + `x-default`。

> 旧的 `/c/<cc>.html` 国家双语落地页(独立 `.ssg` DOM + 一个「在看板打开」链接)已废弃:它与 SPA 脱节,
> 点进去等于重新加载,SEO 价值低。改由 `_worker.js` 同壳 SSR 接管。
"""
from __future__ import annotations

import time
from pathlib import Path
from urllib.parse import quote

from . import util

DEFAULT_SITE = "https://peer.as"
URLS_PER_FILE = 40000   # sitemap 协议上限 5 万 URL / 50MB,留余量分片(每条带 2 个 hreflang 备选)。
LANGS = ("zh", "en")
NET_PER_PAGE = 500      # 与 _worker.js renderNetCountry 的 NET_PER_PAGE 必须一致(分页 URL 才对得上)。
IX_PER_PAGE = 500       # 与 _worker.js renderIxCountry 的 IX_PER_PAGE 必须一致。


def _esc(s) -> str:
    s = str(s if s is not None else "")
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;").replace("'", "&apos;"))


def _url_entry(site: str, path: str, lastmod: str) -> str:
    """一条 <url>:canonical 用 ?lang=zh,附 zh/en 的 hreflang 备选 + x-default(=en)。path 已 URL 编码。"""
    loc = f"{site}{path}"
    sep = "&" if "?" in path else "?"
    alts = "".join(
        f'<xhtml:link rel="alternate" hreflang="{lg}" href="{_esc(loc)}{sep}lang={lg}"/>'
        for lg in LANGS)
    alts += f'<xhtml:link rel="alternate" hreflang="x-default" href="{_esc(loc)}"/>'
    return (f"<url><loc>{_esc(loc)}{sep}lang=zh</loc>"
            f"<lastmod>{lastmod}</lastmod>{alts}</url>")


def _write_urlset(path: Path, entries: list[str]) -> None:
    body = "\n".join(entries)
    path.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" '
        'xmlns:xhtml="http://www.w3.org/1999/xhtml">\n'
        f"{body}\n</urlset>\n", encoding="utf-8")


def generate(out, meta: dict, seo_asns=None, seo_assets=None, seo_networks=None, seo_ixps=None) -> int:
    """写 sitemap 索引 + 分片 + robots。seo_asns / seo_assets = ASN/AS-SET 键列表;
    seo_networks = [{cc,n,...}] 国家分流目录(用于 /networks 及分页);
    seo_ixps = [{cc,n,...}] IX 目录(用于 /ixps 及分页)。

    返回收录的 URL 总数。任何调用方异常已在 export 侧 try/except 兜底。
    """
    out = Path(out)
    site = (meta.get("site_base") or DEFAULT_SITE).rstrip("/")
    seo_asns = seo_asns or []
    seo_assets = seo_assets or []
    seo_networks = seo_networks or []
    seo_ixps = seo_ixps or []
    lastmod = time.strftime("%Y-%m-%d", time.localtime(meta.get("generated_ts") or time.time()))

    # 收集所有可抓取路径(SSR 落地页): 入口页 + 每 ASN(/<asn>) + 每 AS-SET(/asset/<key>)。
    entry_paths = ["/", "/advanced", "/trace", "/probe"]
    asn_paths = [f"/{a}" for a in seo_asns]
    asset_paths = [f"/asset/{quote(str(k), safe='')}" for k in seo_assets]
    # 国家分流目录: /networks 总入口 + 每国 /networks/<cc>(及分页 /networks/<cc>/<p>)。
    net_paths = ["/networks"]
    for c in seo_networks:
        cc = c.get("cc")
        if not cc:
            continue
        net_paths.append(f"/networks/{cc}")
        pages = max(1, -(-int(c.get("n", 0)) // NET_PER_PAGE))   # ceil
        for p in range(2, pages + 1):
            net_paths.append(f"/networks/{cc}/{p}")
    # IX 目录: /ixps 总入口 + 每国 /ixps/<cc>(及分页 /ixps/<cc>/<p>)。
    ixp_paths = ["/ixps"] if seo_ixps else []
    for c in seo_ixps:
        cc = c.get("cc")
        if not cc:
            continue
        ixp_paths.append(f"/ixps/{cc}")
        pages = max(1, -(-int(c.get("n", 0)) // IX_PER_PAGE))   # ceil
        for p in range(2, pages + 1):
            ixp_paths.append(f"/ixps/{cc}/{p}")

    # 清理已废弃的旧国家落地页(/c/*.html + countries.html),避免死胡同页残留被索引。
    import shutil as _shutil
    _shutil.rmtree(out / "c", ignore_errors=True)
    (out / "countries.html").unlink(missing_ok=True)

    smdir = out / "sitemaps"
    smdir.mkdir(parents=True, exist_ok=True)
    # 清掉上次的分片(URL 数随数据变,文件数可能减少 -> 避免残留旧分片被索引)。
    for old in smdir.glob("*.xml"):
        old.unlink()

    shards: list[str] = []   # 子 sitemap 的相对路径(写进索引)

    def _emit(name: str, paths: list[str]) -> None:
        for i in range(0, len(paths), URLS_PER_FILE):
            chunk = paths[i:i + URLS_PER_FILE]
            fn = f"{name}-{i // URLS_PER_FILE}.xml"
            _write_urlset(smdir / fn, [_url_entry(site, p, lastmod) for p in chunk])
            shards.append(f"sitemaps/{fn}")

    _emit("entry", entry_paths)
    _emit("networks", net_paths)
    if ixp_paths:
        _emit("ixps", ixp_paths)
    _emit("asn", asn_paths)
    if asset_paths:
        _emit("asset", asset_paths)

    # sitemap 索引(robots 指向它)
    idx = ['<?xml version="1.0" encoding="UTF-8"?>',
           '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    for s in shards:
        idx.append(f"<sitemap><loc>{_esc(site)}/{s}</loc><lastmod>{lastmod}</lastmod></sitemap>")
    idx.append("</sitemapindex>")
    (out / "sitemap.xml").write_text("\n".join(idx) + "\n", encoding="utf-8")

    (out / "robots.txt").write_text(
        f"User-agent: *\nAllow: /\nSitemap: {site}/sitemap.xml\n", encoding="utf-8")

    n_urls = len(entry_paths) + len(net_paths) + len(ixp_paths) + len(asn_paths) + len(asset_paths)
    util.log(f"  SSG: sitemap {n_urls} URL（{len(shards)} 分片）+ robots.txt"
             f"（ASN {len(asn_paths)} · AS-SET {len(asset_paths)} · networks {len(net_paths)} · ixps {len(ixp_paths)} · 入口 {len(entry_paths)}）")
    return n_urls

# -----------------------------------------------------------------------------
# Local static rendering for /networks and /ixps
# -----------------------------------------------------------------------------
# The hosted site renders these two directory trees in the Cloudflare Worker.
# Local `ipc serve` is intentionally only a static server, so we materialize
# equivalent HTML into dist/ during export.  This keeps local preview behavior
# close to peer.as without requiring Cloudflare/Workers.

_NET_CSS = '''*{box-sizing:border-box}body{margin:0;background:#0a0e15;color:#dde6f0;font-family:system-ui,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;line-height:1.55}a{color:#5b9dff;text-decoration:none}a:hover{text-decoration:underline}.wrap{max-width:1100px;margin:0 auto;padding:28px 20px 64px}header.bar{display:flex;align-items:baseline;gap:14px;margin-bottom:8px}header.bar .brand{font-size:1.5rem;font-weight:700;color:#dde6f0}.brand .hi{color:#5b9dff}.crumb{font-size:.85rem;color:#8f9eb2;margin:6px 0 18px}.crumb a{color:#8f9eb2}h1{font-size:1.5rem;margin:.2em 0}.lede{color:#8f9eb2;margin:.2em 0 1.4em}.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:10px}.grid a{display:flex;justify-content:space-between;gap:10px;background:#121826;border:1px solid #1e2638;border-radius:10px;padding:11px 14px;color:#dde6f0}.grid a:hover{border-color:#5b9dff;text-decoration:none}.grid .n{color:#8f9eb2;font-size:.85rem;white-space:nowrap}ul.asns{list-style:none;padding:0;margin:0;display:grid;grid-template-columns:repeat(auto-fill,minmax(330px,1fr));gap:4px 18px}ul.asns li{padding:5px 0;border-bottom:1px solid #141b2a;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}ul.asns .nm{color:#cdd8e6}ul.asns .pf{color:#8f9eb2;font-size:.8rem}.pager{display:flex;flex-wrap:wrap;gap:8px;margin:22px 0;align-items:center}.pager a,.pager span{padding:6px 11px;border:1px solid #1e2638;border-radius:8px;font-size:.9rem}.pager .cur{background:#1a2336;border-color:#5b9dff;color:#dde6f0}.pager .dis{opacity:.4}footer{margin-top:34px;color:#8f9eb2;font-size:.85rem}'''


def _net_doc(lang: str, title: str, desc: str, canonical: str, body: str) -> str:
    hl = 'zh-CN' if lang == 'zh' else 'en'
    sep = '&' if '?' in canonical else '?'
    return (
        '<!doctype html><html lang="' + hl + '"><head><meta charset="utf-8"/>'
        '<meta name="viewport" content="width=device-width,initial-scale=1"/>'
        f'<title>{_esc(title)}</title><meta name="description" content="{_esc(desc)}"/>'
        '<meta name="robots" content="index,follow"/>'
        f'<link rel="canonical" href="{_esc(canonical)}"/>'
        f'<link rel="alternate" hreflang="zh" href="{_esc(canonical + sep + "lang=zh")}"/>'
        f'<link rel="alternate" hreflang="en" href="{_esc(canonical + sep + "lang=en")}"/>'
        f'<link rel="alternate" hreflang="x-default" href="{_esc(canonical)}"/>'
        f'<meta property="og:title" content="{_esc(title)}"/>'
        f'<meta property="og:description" content="{_esc(desc)}"/>'
        f'<meta property="og:url" content="{_esc(canonical)}"/>'
        f'<style>{_NET_CSS}</style></head><body><div class="wrap">{body}'
        f'<footer><a href="/{"?lang=en" if lang == "en" else ""}">← '
        f'{"Back to TPLINKS" if lang == "en" else "回到 TPLINKS 首页"}</a></footer>'
        '</div></body></html>'
    )


def _lang_q(lang: str) -> str:
    return '?lang=en' if lang == 'en' else ''


def _load_json(path: Path, default):
    try:
        import json
        return json.loads(path.read_text(encoding='utf-8'))
    except Exception:
        return default


def _render_network_pages(out: Path, site: str) -> int:
    """Materialize /networks and /networks/<cc>[/<page>] from data/seo JSON."""
    import math
    seo = out / 'data' / 'seo'
    net = _load_json(seo / 'networks.json', {})
    if not net or not net.get('countries'):
        return 0
    names = _load_json(seo / 'asn.json', {})
    meta = _load_json(out / 'data' / 'meta.json', {})
    asn_names = meta.get('asn_names') or _load_json(out / 'data' / 'asnames.json', {})
    countries = net.get('countries') or []
    by_cc = net.get('asns') or {}
    made = 0

    items = []
    for c in countries:
        cc = str(c.get('cc') or '').upper()
        if not cc:
            continue
        name = c.get('zh') or cc
        items.append(f'<a href="/networks/{cc}"><span>{_esc(name)} <span class="n">({cc})</span></span><span class="n">{int(c.get("n") or 0):,} ASN</span></a>')
    body = (
        '<header class="bar"><a class="brand" href="/">TPLINKS<span class="hi">.COM</span></a></header>'
        '<div class="crumb">首页 / 网络目录</div>'
        '<h1>按国家和地区浏览自治系统(ASN)</h1>'
        f'<p class="lede">{len(countries)} 个国家和地区</p>'
        f'<div class="grid">{"".join(items)}</div>'
    )
    (out / 'networks').mkdir(parents=True, exist_ok=True)
    (out / 'networks' / 'index.html').write_text(
        _net_doc('zh', f'按国家和地区浏览自治系统(ASN) · TPLINKS.COM',
                 f'按国家和地区浏览全球自治系统(ASN):各国家和地区注册的网络、通告前缀与邻居。TPLINKS.COM BGP/IP/ASN 情报目录。',
                 f'{site}/networks', body), encoding='utf-8')
    made += 1

    for c in countries:
        cc = str(c.get('cc') or '').upper()
        all_asns = by_cc.get(cc) or []
        if not cc or not all_asns:
            continue
        pages = max(1, math.ceil(len(all_asns) / NET_PER_PAGE))
        cname = c.get('zh') or cc
        for page in range(1, pages + 1):
            chunk = all_asns[(page - 1) * NET_PER_PAGE: page * NET_PER_PAGE]
            li = []
            for a in chunk:
                akey = str(a)
                vals = names.get(akey) or [0, 0, 0]
                nm = asn_names.get(akey, '') if isinstance(asn_names, dict) else ''
                prefix_count = int(vals[0] or 0) + int(vals[1] or 0) if isinstance(vals, list) else 0
                li.append(f'<li><a href="/{int(a)}">AS{int(a)}</a> <span class="nm">{_esc(nm)}</span> <span class="pf">{prefix_count:,} 前缀</span></li>')
            p_suffix = f' · 第 {page}/{pages} 页' if pages > 1 else ''
            base = f'/networks/{cc}'
            pager = ''
            if pages > 1:
                parts = []
                def purl(p): return base + (f'/{p}' if p > 1 else '')
                parts.append(f'<a href="{purl(page-1)}">上一页</a>' if page > 1 else '<span class="dis">上一页</span>')
                lo, hi = max(1, page-2), min(pages, page+2)
                if lo > 1:
                    parts += [f'<a href="{purl(1)}">1</a>', '<span class="dis">…</span>' if lo > 2 else '']
                for p in range(lo, hi+1):
                    parts.append(f'<span class="cur">{p}</span>' if p == page else f'<a href="{purl(p)}">{p}</a>')
                if hi < pages:
                    parts += ['<span class="dis">…</span>' if hi < pages-1 else '', f'<a href="{purl(pages)}">{pages}</a>']
                parts.append(f'<a href="{purl(page+1)}">下一页</a>' if page < pages else '<span class="dis">下一页</span>')
                pager = '<div class="pager">' + ''.join(x for x in parts if x) + '</div>'
            body = (
                '<header class="bar"><a class="brand" href="/">TPLINKS<span class="hi">.COM</span></a></header>'
                f'<div class="crumb"><a href="/">首页</a> / <a href="/networks">网络目录</a> / {_esc(cname)}</div>'
                f'<h1>{_esc(cname)} 的自治系统</h1><p class="lede">{len(all_asns):,} ASN{p_suffix}</p>'
                f'<ul class="asns">{"".join(li)}</ul>{pager}'
            )
            target = out / 'networks' / cc
            if page > 1:
                target = target / str(page)
            target.mkdir(parents=True, exist_ok=True)
            (target / 'index.html').write_text(
                _net_doc('zh', f'{cname} 的自治系统(ASN){p_suffix} · TPLINKS.COM',
                         f'{cname}({cc})注册的 {len(all_asns):,} 个自治系统(ASN)及其通告前缀。TPLINKS.COM BGP/IP/ASN 目录。',
                         f'{site}{base}{f"/{page}" if page > 1 else ""}', body), encoding='utf-8')
            made += 1
    return made


def _render_ixp_pages(out: Path, site: str) -> int:
    """Materialize /ixps and /ixps/<cc>[/<page>] from data/seo JSON."""
    import math
    seo = out / 'data' / 'seo'
    ix = _load_json(seo / 'ixps.json', {})
    if not ix or not ix.get('countries'):
        return 0
    countries = ix.get('countries') or []
    by_cc = ix.get('ixps') or {}
    made = 0
    items = []
    for c in countries:
        cc = str(c.get('cc') or '').upper()
        if not cc:
            continue
        name = c.get('zh') or cc
        items.append(f'<a href="/ixps/{cc}"><span>{_esc(name)} <span class="n">({cc})</span></span><span class="n">{int(c.get("n") or 0):,} IX</span></a>')
    body = (
        '<header class="bar"><a class="brand" href="/">TPLINKS<span class="hi">.COM</span></a></header>'
        '<div class="crumb">首页 / IX 目录</div>'
        '<h1>按国家和地区浏览互联网交换中心(IXP)</h1>'
        f'<p class="lede">{len(countries)} 个国家和地区</p>'
        f'<div class="grid">{"".join(items)}</div>'
    )
    (out / 'ixps').mkdir(parents=True, exist_ok=True)
    (out / 'ixps' / 'index.html').write_text(
        _net_doc('zh', '按国家和地区浏览互联网交换中心(IXP) · TPLINKS.COM',
                 '按国家和地区浏览全球互联网交换中心(IXP):各地的对等交换点、成员网络与交换网段。TPLINKS.COM BGP/IP/ASN 情报目录。',
                 f'{site}/ixps', body), encoding='utf-8')
    made += 1

    for c in countries:
        cc = str(c.get('cc') or '').upper()
        all_ix = by_cc.get(cc) or []
        if not cc or not all_ix:
            continue
        pages = max(1, math.ceil(len(all_ix) / IX_PER_PAGE))
        cname = c.get('zh') or cc
        for page in range(1, pages + 1):
            chunk = all_ix[(page - 1) * IX_PER_PAGE: page * IX_PER_PAGE]
            li = []
            for row in chunk:
                try:
                    ix_id, nm, city, nets = row
                except (TypeError, ValueError):
                    continue
                loc = f'<span class="nm">{_esc(city)}</span>' if city else ''
                pf = f'<span class="pf">{int(nets or 0):,} 成员</span>'
                li.append(f'<li><a href="/ixp/{int(ix_id)}">{_esc(nm)}</a> {loc} {pf}</li>')
            p_suffix = f' · 第 {page}/{pages} 页' if pages > 1 else ''
            base = f'/ixps/{cc}'
            pager = ''
            if pages > 1:
                parts = []
                def purl(p): return base + (f'/{p}' if p > 1 else '')
                parts.append(f'<a href="{purl(page-1)}">上一页</a>' if page > 1 else '<span class="dis">上一页</span>')
                lo, hi = max(1, page-2), min(pages, page+2)
                if lo > 1:
                    parts += [f'<a href="{purl(1)}">1</a>', '<span class="dis">…</span>' if lo > 2 else '']
                for p in range(lo, hi+1):
                    parts.append(f'<span class="cur">{p}</span>' if p == page else f'<a href="{purl(p)}">{p}</a>')
                if hi < pages:
                    parts += ['<span class="dis">…</span>' if hi < pages-1 else '', f'<a href="{purl(pages)}">{pages}</a>']
                parts.append(f'<a href="{purl(page+1)}">下一页</a>' if page < pages else '<span class="dis">下一页</span>')
                pager = '<div class="pager">' + ''.join(x for x in parts if x) + '</div>'
            body = (
                '<header class="bar"><a class="brand" href="/">TPLINKS<span class="hi">.COM</span></a></header>'
                f'<div class="crumb"><a href="/">首页</a> / <a href="/ixps">IX 目录</a> / {_esc(cname)}</div>'
                f'<h1>{_esc(cname)} 的互联网交换中心</h1><p class="lede">{len(all_ix):,} IXP{p_suffix}</p>'
                f'<ul class="asns">{"".join(li)}</ul>{pager}'
            )
            target = out / 'ixps' / cc
            if page > 1:
                target = target / str(page)
            target.mkdir(parents=True, exist_ok=True)
            (target / 'index.html').write_text(
                _net_doc('zh', f'{cname} 的互联网交换中心(IXP){p_suffix} · TPLINKS.COM',
                         f'{cname}({cc})的 {len(all_ix):,} 个互联网交换中心(IXP)及其成员网络。TPLINKS.COM BGP/IP/ASN 目录。',
                         f'{site}{base}{f"/{page}" if page > 1 else ""}', body), encoding='utf-8')
            made += 1
    return made


def _render_local_directories(out: Path, meta: dict) -> int:
    """Generate local static directory pages so `ipc serve` matches hosted /ixps and /networks."""
    site = (meta.get('site_base') or DEFAULT_SITE).rstrip('/')
    total = 0
    total += _render_network_pages(out, site)
    total += _render_ixp_pages(out, site)
    if total:
        util.log(f'  本地目录 SSG: 生成 {total} 个 /networks + /ixps HTML 页面')
    return total


# Wrap the original generate() so the existing sitemap behavior remains unchanged,
# while local static directory pages are added to the same atomic export tree.
_generate_sitemaps = generate

def generate(out, meta: dict, seo_asns=None, seo_assets=None, seo_networks=None, seo_ixps=None) -> int:
    n = _generate_sitemaps(out, meta, seo_asns, seo_assets, seo_networks, seo_ixps)
    try:
        _render_local_directories(Path(out), meta)
    except Exception as e:  # local directory rendering must never break export
        util.log(f'  ! 本地 /ixps /networks 页面生成失败，继续使用原 SSG: {e}', err=True)
    return n
