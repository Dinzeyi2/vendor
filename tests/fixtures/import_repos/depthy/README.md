# depthy

```python
from depthy import Model, read_image

model = Model(scale=2.0)
model.load('pretrained')

img = read_image('your/image/path')
depth = model.infer_image(img)  # HxW depth map
```
