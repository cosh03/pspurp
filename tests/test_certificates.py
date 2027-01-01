"""https in the packaged Linux app on systems that keep their certificates elsewhere than the build computer (issue #4)."""
import ssl
import sys

import pytest

from pspurp.core import certificates


@pytest.fixture
def packaged(monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "platform", "linux")


def openssl_looks_in(monkeypatch, cafile=None, capath=None):
    monkeypatch.setattr(ssl, "get_default_verify_paths", lambda: ssl.DefaultVerifyPaths(
        cafile, capath, "SSL_CERT_FILE", "/usr/lib/ssl/cert.pem", "SSL_CERT_DIR", "/usr/lib/ssl/certs"))


def test_takes_the_first_file_this_system_has(packaged, monkeypatch, tmp_path):
    openssl_looks_in(monkeypatch)
    empty, good, later = tmp_path / "empty.pem", tmp_path / "good.pem", tmp_path / "later.pem"
    empty.write_text("")
    good.write_text("x")
    later.write_text("x")
    env = {}
    certificates.find(env, (str(tmp_path / "none.pem"), str(empty), str(good), str(later)))
    assert env == {"SSL_CERT_FILE": str(good)}


def test_a_place_that_works_stays(packaged, monkeypatch, tmp_path):
    good = tmp_path / "good.pem"
    good.write_text("x")
    env = {}
    openssl_looks_in(monkeypatch, cafile=str(good))
    certificates.find(env, (str(good),))
    openssl_looks_in(monkeypatch, capath=str(tmp_path))     # not empty: good.pem
    certificates.find(env, (str(good),))
    assert env == {}


def test_an_empty_folder_does_not_count(packaged, monkeypatch, tmp_path):
    good, folder = tmp_path / "good.pem", tmp_path / "certs"
    good.write_text("x")
    folder.mkdir()
    env = {}
    openssl_looks_in(monkeypatch, capath=str(folder))
    certificates.find(env, (str(good),))
    assert env == {"SSL_CERT_FILE": str(good)}


@pytest.mark.parametrize("name", ["SSL_CERT_FILE", "SSL_CERT_DIR"])
def test_the_users_own_setting_stays(packaged, monkeypatch, tmp_path, name):
    good = tmp_path / "good.pem"
    good.write_text("x")
    openssl_looks_in(monkeypatch)
    env = {name: "/his/own"}
    certificates.find(env, (str(good),))
    assert env == {name: "/his/own"}


def test_nothing_changes_outside_the_linux_package(monkeypatch, tmp_path):
    good = tmp_path / "good.pem"
    good.write_text("x")
    openssl_looks_in(monkeypatch)
    env = {}
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.delattr(sys, "frozen", raising=False)
    certificates.find(env, (str(good),))
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "platform", "win32")
    certificates.find(env, (str(good),))
    assert env == {}


def test_no_certificates_anywhere(packaged, monkeypatch, tmp_path):
    openssl_looks_in(monkeypatch)
    env = {}
    certificates.find(env, (str(tmp_path / "none.pem"),))
    assert env == {}
