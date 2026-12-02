from setuptools import setup
setup(name="foldercli", version="1.0.0", packages=["foldercli"], description="Batch tool.",
      entry_points={"console_scripts": ["batchify = foldercli.cli:main"]})
