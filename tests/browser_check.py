"""Drives the real web page in Chrome, with a real model. Uses throwaway organisations and deletes them afterwards.

Run: uv run python tests/browser_check.py [screenshot folder]      (server must be running; EIP_URL overrides the address)
"""
import os
import pathlib
import secrets
import sys
import tempfile

import httpx
import psycopg
from dotenv import dotenv_values
from playwright.sync_api import expect, sync_playwright

URL, env = os.environ.get("EIP_URL", "http://127.0.0.1:8080"), dotenv_values(".env")
shots = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else tempfile.mkdtemp())
pw, A, B = secrets.token_hex(12), "web-" + secrets.token_hex(4), "web-" + secrets.token_hex(4)
expect.set_options(timeout=15_000)
problems = []


def step(name):
    print("PASS", name, flush=True)


def sign_in(page, org, email="a@x.test", password=pw):
    page.get_by_label("Organisation").fill(org)
    page.get_by_label("Email").fill(email)
    page.get_by_label("Password").fill(password)
    page.get_by_role("button", name="Sign in").click()


def ask(page, q, kind=None):
    page.get_by_role("button", name="Ask", exact=True).first.click()
    if kind:
        page.get_by_label("Method").select_option(label=kind)
    page.get_by_label("Question").fill(q)
    page.locator("main button.main").click()
    card = page.locator("article", has_text=q).first
    expect(card).to_be_visible(timeout=120_000)
    return card


def no_sideways_scroll(page, where):
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), f"page scrolls sideways: {where}"


try:
    for s in (A, B):
        httpx.post(URL + "/api/orgs", headers={"X-Bootstrap-Token": env["EIP_BOOTSTRAP_TOKEN"]},
                   json={"slug": s, "name": s, "admin_email": "a@x.test", "admin_password": pw}).raise_for_status()
    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome")
        page = browser.new_page(viewport={"width": 1100, "height": 800})
        page.on("pageerror", lambda e: problems.append(f"script error: {e}"))
        page.on("console", lambda m: problems.append(m.text) if m.type == "error" and "401" not in m.text else None)
        page.goto(URL)
        sign_in(page, A, password="wrong-password")
        expect(page.get_by_role("alert")).to_contain_text("invalid credentials")
        step("wrong password is refused with a message")
        sign_in(page, A)
        page.get_by_role("button", name="Documents").click()
        expect(page.get_by_text("No documents yet")).to_be_visible()
        page.get_by_label("File").set_input_files({"name": "leave.txt", "mimeType": "text/plain", "buffer": b"Every employee gets 24 days of paid leave each year. Unused leave up to 10 days carries over."})
        page.get_by_label("Title").fill("Leave policy")
        page.get_by_role("button", name="Upload").click()
        expect(page.get_by_role("cell", name="Leave policy")).to_be_visible(timeout=60_000)
        step("upload a document")
        page.get_by_role("button", name="Summarise").click()
        expect(page.locator(".answer")).to_contain_text("24", timeout=120_000)
        step("summarise it")
        page.screenshot(path=shots / "documents.png", full_page=True)
        card = ask(page, "How much vacation can I take?")
        expect(card).to_contain_text("24")
        expect(card.locator("blockquote")).to_contain_text("Leave policy")
        step("ask a question and see the source")
        expect(ask(page, "How much of it carries over?")).to_contain_text("10")
        step("ask a follow-up question")
        expect(ask(page, "What are the leave and carry-over limits?", "Multi-step research")).to_contain_text("24")
        step("multi-step research")
        page.screenshot(path=shots / "ask.png", full_page=True)
        page.get_by_role("button", name="Admin").click()
        page.get_by_label("Email").fill("viewer@x.test")
        page.get_by_label("Password").fill(pw)
        page.get_by_role("button", name="Add user").click()
        expect(page.get_by_role("cell", name="viewer@x.test")).to_be_visible()
        expect(page.get_by_text("document.ingest").first).to_be_visible()
        step("add a user and see the audit log")
        page.screenshot(path=shots / "admin.png", full_page=True)
        page.set_viewport_size({"width": 375, "height": 740})
        for tab in ("Ask", "Documents", "Admin"):
            page.get_by_role("button", name=tab, exact=True).first.click()
            page.wait_for_timeout(400)
            no_sideways_scroll(page, tab)
        page.screenshot(path=shots / "phone.png")
        page.set_viewport_size({"width": 1100, "height": 800})
        step("fits a phone screen")
        page.get_by_role("button", name="Sign out").click()
        sign_in(page, A, "viewer@x.test")
        page.get_by_role("button", name="Documents").click()
        expect(page.get_by_role("cell", name="Leave policy")).to_be_visible()
        assert not page.get_by_role("button", name="Upload").count() and not page.get_by_role("button", name="Delete").count() and not page.get_by_role("button", name="Admin").count()
        step("a viewer can read but not upload, delete or administer")
        page.get_by_role("button", name="Sign out").click()
        sign_in(page, B)
        expect(page.locator("header")).to_contain_text(B)
        assert A not in page.content() and "24 days" not in page.content(), "previous user's data still on the page"
        card = ask(page, "How much vacation can I take?")
        expect(card).to_contain_text("cannot answer")
        assert not card.locator("blockquote").count()
        step("another company gets no answer")
        page.get_by_role("button", name="Sign out").click()
        sign_in(page, A)
        page.get_by_role("button", name="Documents").click()
        page.on("dialog", lambda d: d.accept())
        page.get_by_role("button", name="Delete").click()
        expect(page.get_by_text("No documents yet")).to_be_visible()
        step("delete the document")
        browser.close()
finally:
    with psycopg.connect(env["EIP_OWNER_DSN"]) as c:
        for t in ("documents", "audit_log"):
            c.execute(f"DELETE FROM {t} WHERE tenant_id IN (SELECT id FROM tenants WHERE slug = ANY(%s))", ([A, B],))
        c.execute("DELETE FROM tenants WHERE slug = ANY(%s)", ([A, B],))
print("screenshots:", shots)
if problems:
    sys.exit("browser errors: " + "; ".join(problems))
print("no browser errors")
