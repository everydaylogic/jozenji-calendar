import requests, pathlib
O=pathlib.Path(__file__).resolve().parent.parent/'dump'; O.mkdir(exist_ok=True)
H={'Origin':'https://everydaylogic.github.io','Referer':'https://everydaylogic.github.io/','User-Agent':'jozenji-calendar/1.0 github.com/everydaylogic/jozenji-calendar'}
U={'vpfd':'https://www.jma.go.jp/bosai/jmatile/data/wdist/VPFD/040010.json',
'fc':'https://www.jma.go.jp/bosai/forecast/data/forecast/040000.json',
'metno':'https://api.met.no/weatherapi/locationforecast/2.0/complete?lat=38.266&lon=140.869',
'om_jma':'https://api.open-meteo.com/v1/forecast?latitude=38.266&longitude=140.869&hourly=temperature_2m,precipitation,precipitation_probability,snowfall,weather_code,wind_speed_10m&timezone=Asia%2FTokyo&forecast_days=3&models=jma_seamless',
'om_best':'https://api.open-meteo.com/v1/forecast?latitude=38.266&longitude=140.869&hourly=temperature_2m,precipitation,precipitation_probability,snowfall,weather_code,wind_speed_10m&timezone=Asia%2FTokyo&forecast_days=3'}
for n,u in U.items():
    try:
        r=requests.get(u,headers=H,timeout=30); (O/f'{n}.json').write_bytes(r.content)
        print('PROBE',n,r.status_code,len(r.content),{k:v for k,v in r.headers.items() if k.lower() in('access-control-allow-origin','expires','last-modified','cache-control')})
    except Exception as e: print('PROBE',n,e)
