from setuptools import setup

setup(
    name="bit_ui",
    version="0.0.1",
    py_modules=["bit_ui"],
    entry_points={"console_scripts": ["bit_ui = bit_ui:main"]},
)
