from setuptools import setup
setup(
    name='stampserver',
    version='0.0.0',
    py_modules=['stampserver', 'imageops', 'fileops', 'mediaops', 'jobs', 'views', 'recents'],
    entry_points={
        'console_scripts': ['stampserver = stampserver:run']
    },
)
