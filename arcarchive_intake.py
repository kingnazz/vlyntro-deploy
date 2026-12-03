"""Operator-only planned configuration for an ArcArchive native attachment.

Nothing in this module grants host access, invokes an installer, changes DNS,
or admits an invitation. Ordered resources are inputs, not measured facts.
"""
import re
import time
import unicodedata

import fleet
from control import ControlError

FIELDS = ('company', 'admin_email', 'customer_hostname', 'auth_mode', 'capacity_gb',
          'ordered_disk_gb', 'ordered_vcpus', 'ordered_ram_gib', 'ubuntu_version')
META = {'server', 'revision', 'route', 'assertion'}
FQDN = re.compile(r'(?=.{3,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}')
EMAIL_LOCAL = re.compile(r"[A-Za-z0-9._+%-]{1,64}")


def hostname(value, label):
    normalized = value.strip().lower().removesuffix('.') if isinstance(value, str) and len(value) <= 254 else ''
    if not FQDN.fullmatch(normalized) or normalized.rsplit('.', 1)[-1] in ('local', 'localhost', 'internal', 'invalid', 'test'):
        raise ControlError(f'Enter {label} as a public DNS hostname, without a URL path or port.')
    return normalized


def integer(request, field, low, high, label):
    value = request.get(field)
    if not isinstance(value, str) or not re.fullmatch('[0-9]{1,10}', value) or not low <= int(value) <= high:
        raise ControlError(f'{label} must be a whole number between {low} and {high}.')
    return int(value)


def normalize(request):
    if set(request) - set(FIELDS) - META or not set(FIELDS) <= set(request):
        raise ControlError('Provide only the required ArcArchive intake fields.')
    company = request['company']
    if (not isinstance(company, str) or not 1 <= len(company.strip()) <= 120
            or any(unicodedata.category(char).startswith('C') for char in company)):
        raise ControlError('Enter a company name of 1–120 characters without control characters.')
    email = request['admin_email']
    if not isinstance(email, str) or len(email) > 254 or email.count('@') != 1:
        raise ControlError('Enter one customer administrator email address.')
    local, domain = email.strip().rsplit('@', 1)
    if (not EMAIL_LOCAL.fullmatch(local) or '..' in local or local.startswith('.') or local.endswith('.')
            or domain.endswith('.') or domain != domain.strip()):
        raise ControlError('Enter one customer administrator email address.')
    email = local + '@' + hostname(domain, 'the administrator email domain')
    auth, version = request['auth_mode'], request['ubuntu_version']
    if auth not in ('local', 'entra') or version not in ('24.04', '26.04'):
        raise ControlError('Choose local or Microsoft Entra sign-in and a supported Ubuntu LTS version.')
    capacity = integer(request, 'capacity_gb', 1, 1_000_000, 'Contracted archive capacity (GB)')
    disk = integer(request, 'ordered_disk_gb', 1, 1_000_000, 'Ordered disk (GB)')
    if disk < capacity:
        raise ControlError('Ordered disk must be at least the contracted capacity; free space is verified separately.')
    return {'company': company.strip(), 'admin_email': email,
            'customer_hostname': hostname(request['customer_hostname'], 'the customer archive'),
            'auth_mode': auth, 'capacity_gb': capacity, 'ordered_disk_gb': disk,
            'ordered_vcpus': integer(request, 'ordered_vcpus', 1, 256, 'Ordered vCPU'),
            'ordered_ram_gib': integer(request, 'ordered_ram_gib', 1, 4096, 'Ordered RAM (GiB)'),
            'ubuntu_version': version}


def server_row(db, request):
    server = request.get('server')
    if not isinstance(server, str) or not fleet.SERVER_ID.fullmatch(server):
        raise ControlError('Choose a registered native ArcArchive VPS.')
    row = db.execute('SELECT host, status, attachment_mode FROM servers WHERE host=?', (server,)).fetchone()
    if row is None or row['attachment_mode'] != fleet.ARCARC_ATTACHMENT:
        raise ControlError('Native ArcArchive attachment not found.')
    return row


def view(executor, actor, operator, request):
    # Views are called before Executor.handle's operator-route check.
    if not operator:
        raise ControlError('Operator role required')
    with executor.store.connection() as db:
        target = server_row(db, request)
        saved = db.execute('SELECT * FROM arcarchive_intakes WHERE server=?', (target['host'],)).fetchone()
    return {'details': dict(saved) if saved else {}, 'status': 'registered only',
            'editable': target['status'] == 'pending', 'customer_ready': False}


def save(executor, actor, request):
    """Preserve the native attachment state. Never enqueue a job or touch DNS."""
    values = normalize(request)
    revision = integer(request, 'revision', 0, 2 ** 31 - 2, 'Setup revision')
    with executor.store.connection(write=True) as db:
        target = server_row(db, request)
        host = target['host']
        if target['status'] != 'pending':
            raise ControlError('Only a pending native attachment can accept setup details.')
        previous = db.execute('SELECT * FROM arcarchive_intakes WHERE server=?', (host,)).fetchone()
        if (previous['revision'] if previous else 0) != revision:
            raise ControlError('Setup details changed; reload and review them before saving again.')
        planned_hostname = values['customer_hostname']
        if (db.execute('SELECT 1 FROM arcarchive_intakes WHERE customer_hostname=? AND server!=?',
                       (planned_hostname, host)).fetchone()
                or db.execute('SELECT 1 FROM servers WHERE lower(hostname)=? AND host!=?',
                              (planned_hostname, host)).fetchone()):
            raise ControlError('That customer hostname is already recorded for another server.')
        if previous and all(previous[key] == values[key] for key in FIELDS):
            return {'server': host, 'revision': revision, 'status': 'registered only'}
        db.execute('''INSERT INTO arcarchive_intakes (server, company, admin_email, customer_hostname, auth_mode,
                      capacity_gb, ordered_disk_gb, ordered_vcpus, ordered_ram_gib, ubuntu_version, revision, updated)
                      VALUES (?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(server) DO UPDATE SET
                      company=excluded.company, admin_email=excluded.admin_email,
                      customer_hostname=excluded.customer_hostname, auth_mode=excluded.auth_mode,
                      capacity_gb=excluded.capacity_gb, ordered_disk_gb=excluded.ordered_disk_gb,
                      ordered_vcpus=excluded.ordered_vcpus, ordered_ram_gib=excluded.ordered_ram_gib,
                      ubuntu_version=excluded.ubuntu_version, revision=excluded.revision, updated=excluded.updated''',
                   (host, *(values[key] for key in FIELDS), revision + 1, int(time.time())))
        executor.store.record(db, {'id': host, 'actor': actor, 'server': host, 'project': host,
                                   'action': 'ArcArchive intake'}, 'setup details saved',
                              'Operator updated planned configuration. No verification or installation was attempted.')
    return {'server': host, 'revision': revision + 1, 'status': 'registered only'}


def install(executor, state_dir):
    executor.views['arcarchive-intake'] = view
    executor.operator_routes['arcarchive-intake-save'] = save
