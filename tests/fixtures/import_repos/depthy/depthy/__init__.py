"""A toy image model: read a picture, run the model, get a per-pixel depth map back."""
import numpy as np
from PIL import Image


def read_image(path):
    """Load an image as an H x W x 3 uint8 array."""
    return np.asarray(Image.open(path).convert("RGB"))


class Model:
    def __init__(self, scale=1.0):
        self.scale = scale
        self.weights = None

    def load(self, weights):
        self.weights = weights

    def infer_image(self, image):
        """H x W float depth map (brightness x scale)."""
        if self.weights != "pretrained":
            raise RuntimeError("load the weights first")
        return image.astype("float32").mean(axis=2) * self.scale
