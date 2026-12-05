def plot_gaussian(mean=0.0, variance=1.0, xlim=None, ylim=None, label=None):
    """Plot a Gaussian (chart helper)."""
    return {"mean": mean, "variance": variance}


def plot_covariance(mean=(0.0, 0.0), cov=None, std=1.0):
    """Plot a covariance ellipse (chart helper)."""
    return list(mean)
