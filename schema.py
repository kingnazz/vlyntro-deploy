"""Controller database schema and in-place upgrades from Phase 2."""
import hashlib
import json

PHASE_2 = '''
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY, actor TEXT NOT NULL, project TEXT NOT NULL, action TEXT NOT NULL,
    status TEXT NOT NULL, created INTEGER NOT NULL, updated INTEGER NOT NULL, detail TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS active_job ON jobs(project)
    WHERE status IN ('queued', 'running', 'needs review');
CREATE TABLE IF NOT EXISTS journal (
    seq INTEGER PRIMARY KEY, id TEXT NOT NULL, at INTEGER NOT NULL, actor TEXT NOT NULL,
    project TEXT NOT NULL, action TEXT NOT NULL, event TEXT NOT NULL, detail TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS archives (project TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS servers (
    host TEXT PRIMARY KEY, label TEXT NOT NULL, environment TEXT NOT NULL, at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS migrations (
    id TEXT PRIMARY KEY, source TEXT NOT NULL, destination TEXT NOT NULL, actor TEXT NOT NULL, at INTEGER NOT NULL
);
'''

ACTIVE = "('queued', 'dispatched', 'running', 'needs review')"

PHASE_3 = [
    "ALTER TABLE jobs ADD COLUMN server TEXT NOT NULL DEFAULT 'local'",
    "ALTER TABLE jobs ADD COLUMN args TEXT NOT NULL DEFAULT '{}'",
    "ALTER TABLE jobs ADD COLUMN result TEXT NOT NULL DEFAULT '{}'",
    "ALTER TABLE jobs ADD COLUMN command TEXT NOT NULL DEFAULT ''",
    'DROP INDEX IF EXISTS active_job',
    f'CREATE UNIQUE INDEX IF NOT EXISTS active_server_job ON jobs(server, project) WHERE status IN {ACTIVE}',
    "ALTER TABLE journal ADD COLUMN server TEXT NOT NULL DEFAULT 'local'",
    "ALTER TABLE journal ADD COLUMN prev TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE journal ADD COLUMN hash TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE archives ADD COLUMN server TEXT NOT NULL DEFAULT 'local'",
    "ALTER TABLE servers ADD COLUMN hostname TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE servers ADD COLUMN address TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE servers ADD COLUMN provider TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE servers ADD COLUMN location TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE servers ADD COLUMN purpose TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE servers ADD COLUMN status TEXT NOT NULL DEFAULT 'pending'",
    "ALTER TABLE servers ADD COLUMN sign_key TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE servers ADD COLUMN box_key TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE servers ADD COLUMN verifier TEXT NOT NULL DEFAULT ''",
    'ALTER TABLE servers ADD COLUMN code_expires INTEGER NOT NULL DEFAULT 0',
    'ALTER TABLE servers ADD COLUMN enrolled INTEGER NOT NULL DEFAULT 0',
    'ALTER TABLE servers ADD COLUMN last_seen INTEGER NOT NULL DEFAULT 0',
    'ALTER TABLE servers ADD COLUMN last_seq INTEGER NOT NULL DEFAULT 0',
    "ALTER TABLE servers ADD COLUMN agent_version TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE migrations ADD COLUMN status TEXT NOT NULL DEFAULT 'draft'",
    "ALTER TABLE migrations ADD COLUMN plan TEXT NOT NULL DEFAULT '{}'",
    'ALTER TABLE migrations ADD COLUMN updated INTEGER NOT NULL DEFAULT 0',
    "ALTER TABLE migrations ADD COLUMN source_server TEXT NOT NULL DEFAULT 'local'",
    "ALTER TABLE migrations ADD COLUMN destination_project TEXT NOT NULL DEFAULT ''",
    '''CREATE TABLE IF NOT EXISTS commands (
        id TEXT PRIMARY KEY, server TEXT NOT NULL, job TEXT NOT NULL, action TEXT NOT NULL,
        project TEXT NOT NULL, payload TEXT NOT NULL, status TEXT NOT NULL, created INTEGER NOT NULL,
        expires INTEGER NOT NULL, delivered INTEGER NOT NULL DEFAULT 0, finished INTEGER NOT NULL DEFAULT 0,
        timeout INTEGER NOT NULL DEFAULT 900
    )''',
    'CREATE INDEX IF NOT EXISTS pending_commands ON commands(server, status, created)',
    '''CREATE TABLE IF NOT EXISTS telemetry (
        server TEXT PRIMARY KEY, at INTEGER NOT NULL, data TEXT NOT NULL, policy TEXT NOT NULL,
        previous TEXT NOT NULL DEFAULT '{}', capabilities TEXT NOT NULL DEFAULT '{}'
    )''',
    '''CREATE TABLE IF NOT EXISTS alert_rules (
        id TEXT PRIMARY KEY, label TEXT NOT NULL, metric TEXT NOT NULL, comparison TEXT NOT NULL,
        threshold REAL NOT NULL, duration INTEGER NOT NULL, severity TEXT NOT NULL, enabled INTEGER NOT NULL,
        updated INTEGER NOT NULL DEFAULT 0
    )''',
    '''CREATE TABLE IF NOT EXISTS alerts (
        id INTEGER PRIMARY KEY, rule TEXT NOT NULL, server TEXT NOT NULL, subject TEXT NOT NULL,
        severity TEXT NOT NULL, state TEXT NOT NULL, value REAL, detail TEXT NOT NULL,
        started INTEGER NOT NULL, updated INTEGER NOT NULL, resolved INTEGER NOT NULL DEFAULT 0,
        acknowledged TEXT NOT NULL DEFAULT '', notified TEXT NOT NULL DEFAULT ''
    )''',
    "CREATE UNIQUE INDEX IF NOT EXISTS open_alert ON alerts(rule, server, subject) WHERE state IN ('pending', 'firing')",
    '''CREATE TABLE IF NOT EXISTS resource_specs (
        id TEXT PRIMARY KEY, server TEXT NOT NULL, project TEXT NOT NULL, spec TEXT NOT NULL,
        status TEXT NOT NULL, actor TEXT NOT NULL, at INTEGER NOT NULL, job TEXT NOT NULL DEFAULT '',
        override_sha256 TEXT NOT NULL DEFAULT ''
    )''',
    'CREATE INDEX IF NOT EXISTS resource_history ON resource_specs(server, project, at)',
    '''CREATE TABLE IF NOT EXISTS budgets (
        name TEXT PRIMARY KEY, memory INTEGER NOT NULL, note TEXT NOT NULL, position INTEGER NOT NULL
    )''',
    '''CREATE TABLE IF NOT EXISTS templates (
        name TEXT NOT NULL, version TEXT NOT NULL, title TEXT NOT NULL, manifest TEXT NOT NULL, digest TEXT NOT NULL,
        status TEXT NOT NULL, actor TEXT NOT NULL, at INTEGER NOT NULL, PRIMARY KEY (name, version)
    )''',
    '''CREATE TABLE IF NOT EXISTS customers (
        id TEXT PRIMARY KEY, company TEXT NOT NULL, contact TEXT NOT NULL, email TEXT NOT NULL, stage TEXT NOT NULL,
        crm_ref TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT '', created INTEGER NOT NULL, updated INTEGER NOT NULL
    )''',
    'CREATE UNIQUE INDEX IF NOT EXISTS customer_ref ON customers(crm_ref) WHERE crm_ref != \'\'',
    '''CREATE TABLE IF NOT EXISTS instances (
        id TEXT PRIMARY KEY, customer TEXT NOT NULL, server TEXT NOT NULL, project TEXT NOT NULL, kind TEXT NOT NULL,
        template TEXT NOT NULL, version TEXT NOT NULL, status TEXT NOT NULL, hostnames TEXT NOT NULL DEFAULT '{}',
        spec TEXT NOT NULL DEFAULT '{}', expires_at INTEGER NOT NULL DEFAULT 0, created INTEGER NOT NULL,
        updated INTEGER NOT NULL, job TEXT NOT NULL DEFAULT '', detail TEXT NOT NULL DEFAULT '', UNIQUE (server, project)
    )''',
    '''CREATE TABLE IF NOT EXISTS reveals (
        id TEXT PRIMARY KEY, instance TEXT NOT NULL, purpose TEXT NOT NULL, sealed TEXT NOT NULL, actor TEXT NOT NULL,
        created INTEGER NOT NULL, expires INTEGER NOT NULL, revealed INTEGER NOT NULL DEFAULT 0
    )''',
    '''CREATE TABLE IF NOT EXISTS crm_events (
        id TEXT PRIMARY KEY, received INTEGER NOT NULL, type TEXT NOT NULL, customer TEXT NOT NULL,
        detail TEXT NOT NULL, status TEXT NOT NULL
    )''',
    '''CREATE TABLE IF NOT EXISTS promotions (
        id TEXT PRIMARY KEY, customer TEXT NOT NULL, source TEXT NOT NULL, destination_server TEXT NOT NULL,
        destination_project TEXT NOT NULL, mode TEXT NOT NULL, status TEXT NOT NULL, stages TEXT NOT NULL,
        data TEXT NOT NULL DEFAULT '{}', actor TEXT NOT NULL, created INTEGER NOT NULL, updated INTEGER NOT NULL
    )''',
    '''CREATE TABLE IF NOT EXISTS onboarding (
        server TEXT PRIMARY KEY, method TEXT NOT NULL, public_key TEXT NOT NULL, private_key TEXT NOT NULL,
        host_key TEXT NOT NULL DEFAULT '', status TEXT NOT NULL, steps TEXT NOT NULL DEFAULT '[]',
        created INTEGER NOT NULL, updated INTEGER NOT NULL
    )''',
    '''CREATE TABLE IF NOT EXISTS backup_policies (
        server TEXT NOT NULL, project TEXT NOT NULL, schedule TEXT NOT NULL, retention TEXT NOT NULL,
        verify_every INTEGER NOT NULL, enabled INTEGER NOT NULL, updated INTEGER NOT NULL,
        last_run INTEGER NOT NULL DEFAULT 0, last_verify INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (server, project)
    )''',
    '''CREATE TABLE IF NOT EXISTS backups (
        id TEXT PRIMARY KEY, server TEXT NOT NULL, project TEXT NOT NULL, created INTEGER NOT NULL,
        status TEXT NOT NULL, bytes INTEGER NOT NULL DEFAULT 0, manifest TEXT NOT NULL DEFAULT '{}',
        location TEXT NOT NULL DEFAULT '', origin TEXT NOT NULL DEFAULT 'scheduled',
        verified INTEGER NOT NULL DEFAULT 0, verify_status TEXT NOT NULL DEFAULT 'unverified',
        expires INTEGER NOT NULL DEFAULT 0, job TEXT NOT NULL DEFAULT ''
    )''',
    'CREATE INDEX IF NOT EXISTS project_backups ON backups(server, project, created)',
    '''CREATE TABLE IF NOT EXISTS restore_tests (
        id TEXT PRIMARY KEY, backup TEXT NOT NULL, server TEXT NOT NULL, project TEXT NOT NULL,
        target TEXT NOT NULL, at INTEGER NOT NULL, status TEXT NOT NULL, seconds REAL NOT NULL DEFAULT 0,
        detail TEXT NOT NULL DEFAULT '', checks TEXT NOT NULL DEFAULT '[]', job TEXT NOT NULL DEFAULT ''
    )''',
    '''CREATE TABLE IF NOT EXISTS releases (
        id TEXT PRIMARY KEY, server TEXT NOT NULL, project TEXT NOT NULL, images TEXT NOT NULL,
        previous TEXT NOT NULL DEFAULT '{}', revision TEXT NOT NULL DEFAULT '', source TEXT NOT NULL,
        requested_by TEXT NOT NULL, status TEXT NOT NULL, at INTEGER NOT NULL, updated INTEGER NOT NULL,
        job TEXT NOT NULL DEFAULT '', detail TEXT NOT NULL DEFAULT ''
    )''',
    'CREATE INDEX IF NOT EXISTS project_releases ON releases(server, project, at)',
    '''CREATE TABLE IF NOT EXISTS blobs (
        key TEXT PRIMARY KEY, server TEXT NOT NULL, bytes INTEGER NOT NULL, sha256 TEXT NOT NULL,
        created INTEGER NOT NULL, expires INTEGER NOT NULL, readers TEXT NOT NULL DEFAULT '[]',
        chunks INTEGER NOT NULL DEFAULT 0, complete INTEGER NOT NULL DEFAULT 0, limit_bytes INTEGER NOT NULL DEFAULT 0
    )''',
    'CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)',
]

PROVISIONAL_BUDGETS = [
    ('ArcSales', 4 * 1024 ** 3, 'Provisional planning budget. Confirm from measured workload.'),
    ('Vlyntro CRM', 3 * 1024 ** 3, 'Provisional planning budget. Confirm from measured workload.'),
    ('Client deployments', 3 * 1024 ** 3, 'Shared by client production projects and demos.'),
    ('Vlyntro Deploy', 1024 ** 3, 'Dashboard, controller, gateway and tunnel.'),
    ('Shared infrastructure', 2 * 1024 ** 3, 'Caddy, monitoring agent and operating system services.'),
    ('Headroom', 3 * 1024 ** 3, 'Unallocated. Absorbs peaks, page cache and restore rehearsals.'),
]

GENESIS = '0' * 64


def chain_hash(prev, row):
    fields = [row[key] for key in ('seq', 'id', 'at', 'actor', 'server', 'project', 'action', 'event', 'detail')]
    return hashlib.sha256((prev + json.dumps(fields, separators=(',', ':'), ensure_ascii=True)).encode()).hexdigest()


PHASE_4 = [
    # One restic repository per protected instance, with its own NAS account and password. Secrets are sealed
    # to the controller's key (and escrowed to the offline recovery key when one is configured).
    '''CREATE TABLE IF NOT EXISTS backup_repositories (
        server TEXT NOT NULL, project TEXT NOT NULL, user TEXT NOT NULL UNIQUE, rest_secret TEXT NOT NULL,
        password_secret TEXT NOT NULL, escrow TEXT NOT NULL DEFAULT '', secondary_secret TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL, created INTEGER NOT NULL, rotated INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (server, project)
    )''',
    "ALTER TABLE backup_policies ADD COLUMN every INTEGER NOT NULL DEFAULT 86400",
    "ALTER TABLE backup_policies ADD COLUMN last_success INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE backup_policies ADD COLUMN failures INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE backup_policies ADD COLUMN detail TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE backup_policies ADD COLUMN last_maintenance INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE backups ADD COLUMN snapshot TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE backups ADD COLUMN seconds REAL NOT NULL DEFAULT 0",
    "ALTER TABLE backups ADD COLUMN added INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE backups ADD COLUMN files INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE backups ADD COLUMN forgotten INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE backups ADD COLUMN copied TEXT NOT NULL DEFAULT ''",
    'CREATE INDEX IF NOT EXISTS backup_snapshots ON backups(snapshot)',
]


PHASE_5 = [
    "ALTER TABLE backup_policies ADD COLUMN last_prune INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE backup_policies ADD COLUMN last_check INTEGER NOT NULL DEFAULT 0",
]


PHASE_6 = [
    # A server cut off from one project when the project is recovered elsewhere: nothing is dispatched to it for
    # that project again, so it can never be handed the rotated backup credentials.
    '''CREATE TABLE IF NOT EXISTS fences (
        server TEXT NOT NULL, project TEXT NOT NULL, target TEXT NOT NULL, reason TEXT NOT NULL,
        actor TEXT NOT NULL, created INTEGER NOT NULL, PRIMARY KEY (server, project)
    )''',
]


PHASE_7 = [
    # Phase 5: provider connections (tokens sealed to the controller), provisioning intents, server profiles and
    # customer accounts. Money is stored as decimal strings in the provider's currency.
    '''CREATE TABLE IF NOT EXISTS provider_connections (
        id TEXT PRIMARY KEY, provider TEXT NOT NULL, label TEXT NOT NULL, secret TEXT NOT NULL, status TEXT NOT NULL,
        checked INTEGER NOT NULL DEFAULT 0, detail TEXT NOT NULL DEFAULT '', catalog TEXT NOT NULL DEFAULT '{}',
        catalog_at INTEGER NOT NULL DEFAULT 0, discovered TEXT NOT NULL DEFAULT '[]', actor TEXT NOT NULL, created INTEGER NOT NULL
    )''',
    '''CREATE TABLE IF NOT EXISTS provisions (
        id TEXT PRIMARY KEY, connection TEXT NOT NULL, provider TEXT NOT NULL, host TEXT NOT NULL, name TEXT NOT NULL,
        label TEXT NOT NULL, region TEXT NOT NULL, plan TEXT NOT NULL, image TEXT NOT NULL, price TEXT NOT NULL,
        currency TEXT NOT NULL, environment TEXT NOT NULL, customer TEXT NOT NULL DEFAULT '', status TEXT NOT NULL,
        actor TEXT NOT NULL, approved_by TEXT NOT NULL DEFAULT '', approved_at INTEGER NOT NULL DEFAULT 0,
        remote_id TEXT NOT NULL DEFAULT '', address TEXT NOT NULL DEFAULT '', host_key TEXT NOT NULL DEFAULT '',
        ssh_key_id TEXT NOT NULL DEFAULT '', attempts INTEGER NOT NULL DEFAULT 0, detail TEXT NOT NULL DEFAULT '',
        created INTEGER NOT NULL, updated INTEGER NOT NULL
    )''',
    # One live intent per server ID and per provider name; a failed or cancelled one can be quoted again.
    "CREATE UNIQUE INDEX IF NOT EXISTS provision_host ON provisions(host) WHERE status NOT IN ('failed', 'cancelled')",
    "CREATE UNIQUE INDEX IF NOT EXISTS provision_name ON provisions(connection, name) WHERE status NOT IN ('failed', 'cancelled')",
    '''CREATE TABLE IF NOT EXISTS server_profiles (
        host TEXT PRIMARY KEY, owner TEXT NOT NULL DEFAULT 'vlyntro', customer TEXT NOT NULL DEFAULT '',
        class TEXT NOT NULL DEFAULT 'shared', monthly_cost TEXT NOT NULL DEFAULT '', currency TEXT NOT NULL DEFAULT '',
        renewal TEXT NOT NULL DEFAULT '', connection TEXT NOT NULL DEFAULT '', remote_id TEXT NOT NULL DEFAULT '',
        maintenance INTEGER NOT NULL DEFAULT 0, notes TEXT NOT NULL DEFAULT '', updated INTEGER NOT NULL
    )''',
    '''CREATE TABLE IF NOT EXISTS customer_accounts (
        customer TEXT PRIMARY KEY, monthly_revenue TEXT NOT NULL DEFAULT '', currency TEXT NOT NULL DEFAULT '',
        renewal TEXT NOT NULL DEFAULT '', updated INTEGER NOT NULL
    )''',
]


PHASE_8 = [
    # Phase 5 stages 6-7: packages from GitHub, Cloudflare zones and the history of every application change.
    '''CREATE TABLE IF NOT EXISTS package_sources (
        id TEXT PRIMARY KEY, owner TEXT NOT NULL, repo TEXT NOT NULL, ref TEXT NOT NULL, path TEXT NOT NULL,
        secret TEXT NOT NULL DEFAULT '', status TEXT NOT NULL, revision TEXT NOT NULL DEFAULT '', name TEXT NOT NULL DEFAULT '',
        version TEXT NOT NULL DEFAULT '', checked INTEGER NOT NULL DEFAULT 0, detail TEXT NOT NULL DEFAULT '',
        actor TEXT NOT NULL, created INTEGER NOT NULL, UNIQUE (owner, repo, path)
    )''',
    '''CREATE TABLE IF NOT EXISTS dns_zones (
        id TEXT PRIMARY KEY, zone TEXT NOT NULL UNIQUE, zone_id TEXT NOT NULL, secret TEXT NOT NULL, status TEXT NOT NULL,
        checked INTEGER NOT NULL DEFAULT 0, actor TEXT NOT NULL, created INTEGER NOT NULL
    )''',
    '''CREATE TABLE IF NOT EXISTS deployments (
        id TEXT PRIMARY KEY, instance TEXT NOT NULL, kind TEXT NOT NULL, status TEXT NOT NULL, steps TEXT NOT NULL DEFAULT '[]',
        detail TEXT NOT NULL DEFAULT '', actor TEXT NOT NULL, job TEXT NOT NULL DEFAULT '', created INTEGER NOT NULL,
        updated INTEGER NOT NULL
    )''',
    'CREATE INDEX IF NOT EXISTS instance_deployments ON deployments(instance, created)',
    'CREATE INDEX IF NOT EXISTS deployment_jobs ON deployments(job)',
]

REPOSITORY_HOSTING = [
    '''CREATE TABLE IF NOT EXISTS repository_reviews (
        id TEXT PRIMARY KEY, actor TEXT NOT NULL, expires INTEGER NOT NULL, release TEXT NOT NULL,
        instance TEXT NOT NULL DEFAULT ''
    )''',
    '''CREATE TABLE IF NOT EXISTS application_dns (
        hostname TEXT PRIMARY KEY, instance TEXT NOT NULL, zone TEXT NOT NULL, address TEXT NOT NULL,
        marker TEXT NOT NULL UNIQUE, record TEXT NOT NULL DEFAULT ''
    )''',
]

# Connect GitHub: one read-only GitHub App installation, the repositories it lists, and operator approvals. Additive
# tables only, so the previous image opens the same database.
GITHUB_APP = [
    '''CREATE TABLE IF NOT EXISTS github_app (
        id INTEGER PRIMARY KEY CHECK (id = 1), app_id INTEGER NOT NULL, installation INTEGER NOT NULL, account TEXT NOT NULL,
        account_id INTEGER NOT NULL, selection TEXT NOT NULL, permissions TEXT NOT NULL, secret TEXT NOT NULL,
        actor TEXT NOT NULL, created INTEGER NOT NULL, synced INTEGER NOT NULL DEFAULT 0, attempted INTEGER NOT NULL DEFAULT 0,
        detail TEXT NOT NULL DEFAULT ''
    )''',
    '''CREATE TABLE IF NOT EXISTS github_repositories (
        id INTEGER PRIMARY KEY, name TEXT NOT NULL, private INTEGER NOT NULL, fork INTEGER NOT NULL, archived INTEGER NOT NULL,
        branch TEXT NOT NULL, pushed INTEGER NOT NULL, present INTEGER NOT NULL, seen INTEGER NOT NULL,
        scan TEXT NOT NULL DEFAULT '{}', scanned INTEGER NOT NULL DEFAULT 0
    )''',
    '''CREATE TABLE IF NOT EXISTS repository_approvals (
        repository TEXT PRIMARY KEY, repository_id INTEGER NOT NULL UNIQUE, policy TEXT NOT NULL, revision TEXT NOT NULL,
        workflow_state TEXT NOT NULL, checked INTEGER NOT NULL, actor TEXT NOT NULL, created INTEGER NOT NULL
    )''',
    '''CREATE TABLE IF NOT EXISTS github_drafts (
        id TEXT PRIMARY KEY, actor TEXT NOT NULL, expires INTEGER NOT NULL, draft TEXT NOT NULL
    )''',
    '''CREATE TABLE IF NOT EXISTS github_ai (
        id INTEGER PRIMARY KEY CHECK (id = 1), secret TEXT NOT NULL, actor TEXT NOT NULL, created INTEGER NOT NULL
    )''',
]


# Phase 7: production releases of reviewed repository applications. Additive: the previous image opens the database.
# lock is '<server>/<project>' while a release is running or needs review, NULL otherwise; UNIQUE allows many NULLs.
PRODUCTION_RELEASES = [
    '''CREATE TABLE IF NOT EXISTS production_releases (
        id TEXT PRIMARY KEY, application TEXT NOT NULL DEFAULT '', source TEXT NOT NULL, repository TEXT NOT NULL,
        revision TEXT NOT NULL, manifest_digest TEXT NOT NULL, server TEXT NOT NULL, project TEXT NOT NULL,
        hostnames TEXT NOT NULL, kind TEXT NOT NULL, strategy TEXT NOT NULL, state TEXT NOT NULL, steps TEXT NOT NULL,
        generation INTEGER NOT NULL DEFAULT 0, job TEXT NOT NULL DEFAULT '', previous TEXT NOT NULL DEFAULT '',
        recovery_point TEXT NOT NULL DEFAULT '', lock TEXT UNIQUE, actor TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '',
        created INTEGER NOT NULL, updated INTEGER NOT NULL
    )''',
    'CREATE INDEX IF NOT EXISTS production_release_state ON production_releases(state, created)',
]


def _apply(db, statements):
    for statement in statements:
        if 'ADD COLUMN' in statement:
            words = statement.split()
            table, column = words[2], words[5]
            if any(row[1] == column for row in db.execute(f'PRAGMA table_info({table})')):
                continue
        db.execute(statement)


def migrate(db):
    db.executescript(PHASE_2)
    version = db.execute('PRAGMA user_version').fetchone()[0]
    if version < 3:
        for statement in PHASE_3:
            if 'ADD COLUMN' in statement:
                words = statement.split()
                table, column = words[2], words[5]
                if any(row[1] == column for row in db.execute(f'PRAGMA table_info({table})')):
                    continue
            db.execute(statement)
        db.execute("UPDATE servers SET status='pending' WHERE status=''")
        db.execute('UPDATE migrations SET updated=at WHERE updated=0')
        for position, (name, memory, note) in enumerate(PROVISIONAL_BUDGETS):
            db.execute('INSERT OR IGNORE INTO budgets VALUES (?,?,?,?)', (name, memory, note, position))
        prev = GENESIS
        for row in db.execute('SELECT * FROM journal ORDER BY seq').fetchall():
            row = dict(zip([column[0] for column in db.execute('SELECT * FROM journal LIMIT 0').description], row))
            digest = chain_hash(prev, row)
            db.execute('UPDATE journal SET prev=?, hash=? WHERE seq=?', (prev, digest, row['seq']))
            prev = digest
        db.execute('PRAGMA user_version=3')
    if db.execute('PRAGMA user_version').fetchone()[0] < 4:
        _apply(db, PHASE_4)
        db.execute('PRAGMA user_version=4')
    if db.execute('PRAGMA user_version').fetchone()[0] < 5:
        _apply(db, PHASE_5)
        db.execute('PRAGMA user_version=5')
    if db.execute('PRAGMA user_version').fetchone()[0] < 6:
        _apply(db, PHASE_6)
        db.execute('PRAGMA user_version=6')
    if db.execute('PRAGMA user_version').fetchone()[0] < 7:
        _apply(db, PHASE_7)
        db.execute('PRAGMA user_version=7')
    if db.execute('PRAGMA user_version').fetchone()[0] < 8:
        _apply(db, PHASE_8)
        db.execute('PRAGMA user_version=8')
    # Independent, additive application tables coexist with the ArcArchive schema migration.
    _apply(db, REPOSITORY_HOSTING)
    _apply(db, GITHUB_APP)
    _apply(db, PRODUCTION_RELEASES)


def verify_chain(db):
    """Return (verified_rows, first_broken_seq or None)."""
    prev, count = GENESIS, 0
    cursor = db.execute('SELECT * FROM journal ORDER BY seq')
    names = [column[0] for column in cursor.description]
    for values in cursor:
        row = dict(zip(names, values))
        if row['prev'] != prev or row['hash'] != chain_hash(prev, row):
            return count, row['seq']
        prev, count = row['hash'], count + 1
    return count, None
