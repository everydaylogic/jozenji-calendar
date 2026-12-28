import requests, pathlib, time
O=pathlib.Path(__file__).resolve().parent.parent/'dump'; O.mkdir(exist_ok=True); (O/'x.txt').write_text('x')
u='https://www.jma.go.jp/bosai/jmatile/data/wdist/VPFD/040010.json'
for i in range(12):
    o=i%3!=0; r=requests.get(u,headers={'Origin':'https://everydaylogic.github.io'} if o else {},timeout=30)
    print('PROBE origin' if o else 'PROBE none',r.status_code,r.headers.get('access-control-allow-origin'),r.headers.get('vary'),r.headers.get('x-cache')); time.sleep(2)
