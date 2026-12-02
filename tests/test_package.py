import denoise


def test_package_reports_its_installed_version() -> None:
    assert denoise.__version__ == "0.1.0"
