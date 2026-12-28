import requests, pathlib, re
O=pathlib.Path(__file__).resolve().parent.parent/'dump'; O.mkdir(exist_ok=True)
base='https://www.jma.go.jp/bosai/forecast/'
r=requests.get(base,timeout=30); r.encoding='utf-8'; (O/'fc_page.html').write_text(r.text)
for i,s in enumerate(re.findall(r'<script[^>]+src="([^"]+)"',r.text)):
    u=requests.compat.urljoin(base,s)
    try:
        t=requests.get(u,timeout=30); t.encoding='utf-8'
        if 'くもり' in t.text or 'TELOP' in t.text.upper(): (O/f'fc_{i}.js').write_text(t.text); print('PROBE',u,len(t.text))
    except Exception as e: print('PROBE',u,e)
for n in ('040000','010000'):
    pass
