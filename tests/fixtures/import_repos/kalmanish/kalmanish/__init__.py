"""filterpy-style layout: the real algorithm is a stateful class; the only free functions plot."""
from kalmanish.kalman import KalmanFilter, MovingAverage, Rating, rate_1vs1, win_probability
from kalmanish.plotting.gauss import plot_gaussian, plot_covariance
