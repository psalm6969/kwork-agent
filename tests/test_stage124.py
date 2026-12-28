import asyncio
import json
from hashlib import sha256
from io import BytesIO

import pytest
from pypdf import PdfWriter

from agency.project_runtime import source_text
from agency.research import ResearchError
from agency.research_browser import public_post
from agency.source_archive import SourceArchive
from agency.store import Store
from agency.wasm import GuestError


def test_public_records_and_diagnostics():
    data = {"sheets":{"Companies":[["ИНН","ОГРН","Телефон","Email"],
        ["7707083893","1027700132195","+7 812 555 00 00","info@example.org"]]},
        "proofs":[[{"url":"https://example.org","quote":"ИНН 7707083893"}]]}
    body = json.dumps(data,ensure_ascii=False,indent=2)
    assert source_text("result.json",body)==body
    for text, rule in [('{"token":"sample-value"}',"credential_or_sensitive_key"),
                       ('{"a":1,"a":2}',"duplicate_json_keys"),
                       ('{"x":"sample-value"', "incomplete_structured_data")]:
        with pytest.raises(GuestError) as failure:
            source_text("result.json",text)
        assert "file=result.json" in str(failure.value) and rule in str(failure.value)
        assert "sample-value" not in str(failure.value)
    with pytest.raises(GuestError) as failure:
        source_text("private-name.py","password='sample-value'")
    assert "private-name" not in str(failure.value)


def test_public_post_requires_exact_search_and_public_consent():
    url = "https://example.org/search"
    policy = {url:("q",{"page"})}
    assert public_post(url,"q=demo&page=1","demo",policy)
    for body in ("q=other","q=demo&action=delete","q=demo&q=demo","q=demo&password=demo"):
        assert not public_post(url,body,"demo",policy)
    assert not public_post(url,"q=demo",None,policy)
    assert not public_post(url+"/other","q=demo","demo",policy)
    endpoint = "https://egrul.nalog.ru/"
    body = "vyp3CaptchaToken=&page=&query=1234567890&region=&PreventChromeAutocomplete="
    assert public_post(endpoint,body,"1234567890")
    assert not public_post(endpoint,body.replace("Token=","Token=invalid"),"1234567890")
    assert not public_post(endpoint,body+"invalid","1234567890")


def test_checkpoint_and_pdf_integrity(tmp_path):
    db = Store(tmp_path/"source.db",simulation=True)
    archive = SourceArchive(db,"order")
    data = {"result.json":'{"records":[{"inn":"7707083893"}]}'}
    archive.save_workspace("turn",data)
    assert SourceArchive(db,"order").workspace("turn")==data
    assert SourceArchive(db,"other").workspace("turn") is None
    writer = PdfWriter()
    writer.add_blank_page(width=100,height=100)
    file = BytesIO()
    writer.write(file)
    with pytest.raises(ResearchError):
        archive.save("https://example.org/empty.pdf",file.getvalue())
    assert archive.body("https://example.org/empty.pdf")[1]==sha256(file.getvalue()).hexdigest()


def test_registry_status_must_be_explicit_and_consistent(tmp_path):
    from agency.table_delivery import verify_rows
    archive = SourceArchive(Store(tmp_path/"qa.db",simulation=True),"trial")
    inn = "7707083893"
    sheets = {"List":[["ИНН"],[inn]]}
    for i, (status, extra, accepted) in enumerate([
        ("Статус организации: действующая","",True),
        ("Действующий устав","",False),
        ("Статус: действующее","\nПрекращение деятельности",False),
        ("Сведения о регистрации","",False),
    ]):
        url = f"https://example.nalog.ru/{i}"
        quote = f"ИНН {inn} {status}"
        archive.save(url,(quote+extra).encode())
        args = (sheets,[[dict(url=url,quote=quote)]],archive,1,"ЕГРЮЛ")
        if accepted:
            assert verify_rows(*args)
        else:
            with pytest.raises(GuestError, match="registry status"):
                verify_rows(*args)
