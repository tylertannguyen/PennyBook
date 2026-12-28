"""Hosted Pennybook with managed OIDC, personal workspaces, and a public demo."""

import streamlit as st

from app import APP_DIR, public_demo_database, render_workspace
from budget.database import BudgetStorageError


def database_url() -> str | None:
    try:
        url = st.secrets["pennybook"]["database_url"]
        auth = st.secrets["auth"]
        google = auth["google"]
        required = (
            url, auth["redirect_uri"], auth["cookie_secret"], google["client_id"],
            google["client_secret"], google["server_metadata_url"],
        )
    except (FileNotFoundError, KeyError, TypeError):
        return None
    if not all(isinstance(value, str) and value.strip() for value in required):
        return None
    if len(auth["cookie_secret"].encode()) < 32:
        return None
    return url


def enter_workspace(scope: tuple[str, ...]) -> None:
    if st.session_state.get("workspace_scope") != scope:
        st.session_state.clear()
        st.session_state["workspace_scope"] = scope


def workspace_navigation() -> None:
    st.sidebar.html(
        '<nav class="workspace-navigation" aria-label="Budget views">'
        '<a href="#overview">Overview</a> · <a href="#transactions">Transactions</a><br>'
        '<a href="#recurring-charges">Recurring Charges</a> · <a href="#receipts">Receipts</a></nav>'
    )


def render_landing(*, sign_in_available: bool) -> None:
    with st.container(key="overview"):
        st.html(APP_DIR / "overview.css")
        with st.container(key="overview_heading"):
            st.html('<div class="overview-identity">Pennybook</div>')
            st.title("Your budget, month by month")
        st.write("Track spending, set monthly limits, and review recurring charges.")
        with st.container(horizontal=True):
            if st.button("Continue with Google", type="primary", disabled=not sign_in_available):
                st.login("google")
            if st.button("Try the demo"):
                enter_workspace(("demo",))
                st.rerun()
        if not sign_in_available:
            st.caption("Google sign-in is unavailable. You can still try the demo.")


def staging_allows_workspace() -> bool:
    test_emails = st.secrets["pennybook"].get("test_user_emails")
    if test_emails is None:
        return True
    email = st.user.get("email")
    return (
        isinstance(test_emails, list)
        and isinstance(email, str)
        and st.user.get("email_verified") is True
        and email.strip().casefold() in {
            entry.strip().casefold() for entry in test_emails if isinstance(entry, str) and entry.strip()
        }
    )


def render_account(url: str | None) -> None:
    issuer = st.user.get("iss")
    subject = st.user.get("sub")
    verified_identity = (
        isinstance(issuer, str) and bool(issuer.strip())
        and isinstance(subject, str) and bool(subject.strip())
    )
    enter_workspace(("account", issuer, subject) if verified_identity else ("invalid-account",))

    st.sidebar.header("Your account")
    display = st.user.get("email") or st.user.get("name")
    st.sidebar.text(display if isinstance(display, str) and display else "Signed in with Google")
    if st.sidebar.button("Sign out"):
        st.session_state.clear()
        st.logout()
        st.stop()
    workspace_navigation()

    if not verified_identity:
        st.error("Google sign-in did not provide a verified issuer and subject. Sign out and try again.")
        return
    if url is None:
        st.error("Personal workspaces are unavailable. Try again later.")
        return
    if not staging_allows_workspace():
        st.error("Personal staging workspaces are available to approved Google test users.")
        return
    from budget.postgres import PostgresBudgetDatabase

    try:
        db = PostgresBudgetDatabase(url, issuer=issuer, subject=subject)
    except BudgetStorageError as error:
        st.error(str(error))
        return
    render_workspace(db, mode="account")


def main() -> None:
    st.set_page_config(page_title="Pennybook", page_icon="💵", layout="wide")
    st.set_option("client.showErrorDetails", "none")
    url = database_url()
    # Managed OIDC is the only source for claims that grant workspace access.
    headers = st.get_option("server.trustedUserHeaders")
    oidc_only = not isinstance(headers, dict) or not {"is_logged_in", "iss", "sub"}.intersection(
        headers.values()
    )

    if oidc_only and st.user.get("is_logged_in") is True:
        render_account(url)
    elif st.session_state.get("workspace_scope") == ("demo",):
        st.sidebar.header("Demo data")
        if st.sidebar.button("Back to sign in"):
            enter_workspace(("landing",))
            st.rerun()
        workspace_navigation()
        st.caption("Public demo with synthetic data. Changes stay in this session and reset in a new session.")
        render_workspace(public_demo_database(), mode="demo")
    else:
        enter_workspace(("landing",))
        render_landing(sign_in_available=oidc_only and url is not None)


if __name__ == "__main__":
    main()
