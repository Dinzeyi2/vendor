# tracks

```python
import tracks

with tracks.open('samples/route.trk') as route:
    for lat, lon in route.points:
        print(f'Point at ({lat},{lon})')
```
