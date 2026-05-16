from setuptools import setup, find_packages

setup(
    name="autofix-ai",
    version="5.0.0",
    description="Autonomous Python debugging engine SDK",
    long_description=open("../README.md").read(),
    long_description_content_type="text/markdown",
    author="AutoFix AI",
    url="https://github.com/autofix-ai/autofix-ai",
    py_modules=["autofix_ai"],
    python_requires=">=3.10",
    install_requires=["httpx>=0.27"],
    entry_points={"console_scripts": ["autofix=autofix_ai:main"]},
    classifiers=[
        "Programming Language :: Python :: 3",
        "License :: OSI Approved :: MIT License",
        "Development Status :: 4 - Beta",
        "Intended Audience :: Developers",
        "Topic :: Software Development :: Debuggers",
    ],
)
