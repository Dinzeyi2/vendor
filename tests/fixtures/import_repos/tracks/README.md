# tracks

Count the points of a track:

```python
import tracks

with tracks.open('samples/route.trk') as route:
    n = len(route.points)
```

Print them:

```python
with tracks.open('samples/route.trk') as route:
    for lat, lon in route.points:
        print(f'Point at ({lat},{lon})')
```
