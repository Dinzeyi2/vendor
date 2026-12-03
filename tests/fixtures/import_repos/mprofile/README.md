# mprofile

```python
import mprofile
import numpy as np

if __name__ == "__main__":
    your_time_series = np.random.rand(3000)
    window_size = 50  # Approximately, how many data points might be found in a pattern

    matrix_profile = mprofile.stump(your_time_series, m=window_size)
```
