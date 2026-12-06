"""The SAML ACS route end to end: CSRF exemption and single-use assertions.

The IdP posts the SAMLResponse as a cross-site form with no CSRF token. The
form-CSRF hook in app.py rejected every such POST with a 303 "session expired",
so no SAML login could finish; conftest turns CSRF off for the suite, which is
why nothing caught it. These tests turn it back on.

A signed assertion is a bearer token until it expires, so the ACS also records
each assertion ID and refuses a second use.
"""

import uuid

import pytest

from tests.test_saml import _build_response, certkey  # noqa: F401
from tests.test_csrf_enforcement import csrf_app  # noqa: F401

HOST = 'http://localhost'
ACS = HOST + '/auth/sso/acs'
AUDIENCE = HOST + '/auth/sso/saml/metadata'


@pytest.fixture
def saml_org(db_session, certkey, monkeypatch):  # noqa: F811
    from models import db, Organization, OrganizationDomain
    monkeypatch.delenv('BASE_URL', raising=False)
    cert_pem, _ = certkey
    tag = uuid.uuid4().hex[:8]
    org = Organization(name='Acme SAML', slug=f'acme-saml-{tag}', owner_id=1,
                       sso_enabled=True, sso_provider='saml',
                       sso_config={'provider': 'saml',
                                   'idp_entity_id': 'https://idp.example.com/saml/metadata',
                                   'idp_sso_url': 'https://idp.example.com/sso',
                                   'idp_x509_cert': cert_pem})
    db.session.add(org)
    db.session.commit()
    db.session.add(OrganizationDomain(organization_id=org.id, domain=f'acme-{tag}.com', verified=True))
    db.session.commit()
    org.test_domain = f'acme-{tag}.com'
    yield org


def _post(client, org, certkey, **kw):  # noqa: F811
    cert_pem, key_pem = certkey
    resp = _build_response(cert_pem, key_pem, audience=AUDIENCE, recipient=ACS,
                           nameid=f'alice@{org.test_domain}', **kw)
    return client.post('/auth/sso/acs', data={'SAMLResponse': resp,
                                              'RelayState': f'{org.id}||'})


def _logged_in(resp):
    return resp.status_code == 302 and resp.headers['Location'].endswith('/chat')


def test_acs_is_not_rejected_by_csrf(csrf_app, client, saml_org, certkey):  # noqa: F811
    resp = _post(client, saml_org, certkey)
    assert resp.status_code != 303, 'form-CSRF hook rejected the IdP POST'
    assert _logged_in(resp)


def test_same_assertion_cannot_log_in_twice(client, saml_org, certkey):  # noqa: F811
    from models import SamlAssertionUse
    assert _logged_in(_post(client, saml_org, certkey))
    assert SamlAssertionUse.query.filter_by(organization_id=saml_org.id).count() == 1

    with client.session_transaction() as s:
        s.clear()
    replay = _post(client, saml_org, certkey)
    assert not _logged_in(replay)
    assert replay.headers['Location'].endswith('/login')


def test_assertion_id_from_identity(certkey):  # noqa: F811
    from services import saml_service
    from tests.test_saml import _config, ACS as T_ACS, AUDIENCE as T_AUD
    cert_pem, key_pem = certkey
    ident = saml_service.parse_and_validate_response(
        _config(cert_pem), _build_response(cert_pem, key_pem), T_ACS, T_AUD)
    assert ident.assertion_id == '_assertion-1'
    assert ident.expires_at is not None


def test_claim_requires_id_and_expiry(db_session):
    from services import saml_service
    from services.sso_service import Identity, SSOError
    ident = Identity(subject='a', email='a@x.com', email_verified=True, name=None,
                     provider='saml')
    with pytest.raises(SSOError):
        saml_service.claim_assertion(1, ident)
