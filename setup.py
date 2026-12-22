from pathlib import Path
from setuptools import setup, find_packages

here = Path(__file__).parent
long_description = (here / "README.md").read_text(encoding="utf-8")

setup(
    name="harambee-sdk",
    version="0.1.0",
    description="Harambee Protocol Python SDK",
    long_description=long_description,
    long_description_content_type="text/markdown",
    author="Harambee Protocol",
    url="https://github.com/harambeeprotocolke/hbpy",
    project_urls={
        "Source": "https://github.com/harambeeprotocolke/hbpy",
        "Issues": "https://github.com/harambeeprotocolke/hbpy/issues",
    },
    license="MIT",
    packages=find_packages(exclude=["tests", "tests.*"]),
    python_requires=">=3.8",
    install_requires=["requests>=2.28.0"],
    classifiers=[
        "License :: OSI Approved :: MIT License",
        "Programming Language :: Python :: 3",
        "Programming Language :: Python :: 3 :: Only",
        "Operating System :: OS Independent",
        "Topic :: Software Development :: Libraries",
    ],
)
