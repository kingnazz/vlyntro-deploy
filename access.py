"""Verify Cloudflare Access application assertions and enforce exact email roles."""
import os
import re

ASSERTION_HEADER = 'Cf-Access-Jwt-Assertion'
EMAIL = re.compile(r'[^\s,@]+@[^\s,@]+\.[^\s,@]+')
TEAM = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?')


def addresses(value):
    individuals = frozenset(item.strip().casefold() for item in value.split(',') if item.strip())
    if any(not EMAIL.fullmatch(item) for item in individuals):
        raise ValueError('Access roles require exact email addresses')
    return individuals


class Access:
    def __init__(self, team, audience, viewers, operators, keys=None):
        import jwt

        if not TEAM.fullmatch(team) or not re.fullmatch('[a-f0-9]{64}', audience):
            raise ValueError('Set a valid Cloudflare team and Access application audience')
        self.issuer = f'https://{team}.cloudflareaccess.com'
        self.audience = audience
        self.operators = addresses(operators)
        self.viewers = addresses(viewers) | self.operators
        if not self.viewers:
            raise ValueError('Access requires at least one explicitly authorized email')
        self.keys = keys or jwt.PyJWKClient(self.issuer + '/cdn-cgi/access/certs', timeout=2)

    @classmethod
    def configured(cls):
        return cls(*(os.environ.get(key, '') for key in
                     ('ACCESS_TEAM', 'ACCESS_AUDIENCE', 'ACCESS_VIEWERS', 'ACCESS_OPERATORS')))

    def identity(self, assertion):
        import jwt

        if not isinstance(assertion, str) or not 0 < len(assertion) <= 8192:
            return None
        try:
            header = jwt.get_unverified_header(assertion)
            if header.get('alg') != 'RS256' or not re.fullmatch('[A-Za-z0-9_-]{1,128}', header.get('kid', '')):
                return None
            key = self.keys.get_signing_key_from_jwt(assertion).key
            claims = jwt.decode(assertion, key, algorithms=['RS256'], audience=self.audience, issuer=self.issuer,
                                options={'require': ['iss', 'aud', 'exp', 'iat', 'sub', 'email', 'type']})
            email = claims['email'].casefold()
            if claims['type'] == 'app' and email in self.viewers:
                return email
        except (jwt.PyJWTError, TypeError, AttributeError, OSError, ValueError):
            pass
        return None
