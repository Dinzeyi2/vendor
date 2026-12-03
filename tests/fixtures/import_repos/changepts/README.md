# changepts

```python
import changepts as cpt

n_samples, dim, sigma = 200, 3, 0.5
n_bkps = 2
signal, bkps = cpt.pw_constant(n_samples, dim, n_bkps, noise_std=sigma)

algo = cpt.Pelt(model="rbf").fit(signal)
result = algo.predict(pen=3)
```
