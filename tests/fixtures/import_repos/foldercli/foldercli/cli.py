import argparse
import os


def main():
    p = argparse.ArgumentParser()
    p.add_argument("-i", required=True)
    p.add_argument("-o", required=True)
    a = p.parse_args()
    for name in os.listdir(a.i):
        open(os.path.join(a.o, name), "w").write(name)
