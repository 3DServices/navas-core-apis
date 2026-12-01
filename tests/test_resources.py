"""
Resources, end to end: Default resources, strict user tagging, the staff
endpoints the CMS uses (resources and per-user tags), /resources/mine that the
apps read, and the policy on the geofence, geofence group and event rule
routes the apps call.

Runs the real app (Flask test client) against a THROWAWAY database. It creates
and deletes its own clients, users and elements, all with the prefix rtst_.

    RESOURCES_TEST_DATABASE_URL=postgresql://.../narva_restest_db \
    JWT_SECRET=... CASSANDRA_PASSWORD=... \
    python3 -m unittest tests.test_resources -v

It refuses to run against the production database (narva_dbl).
"""
import json
import os
import sys
import unittest
import uuid

TEST_DB = os.environ.get('RESOURCES_TEST_DATABASE_URL', '')
if TEST_DB:
    os.environ['DATABASE_URL'] = TEST_DB
    os.environ['AUTH_GATE_MODE'] = 'enforce'
    os.environ.setdefault('JWT_SECRET', 'rtst-' + uuid.uuid4().hex)
    os.environ.setdefault('CASSANDRA_PASSWORD', 'unused-by-these-tests')

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
MIGRATIONS = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'database', 'migrations')

P = 'rtst_'
CLIENT = P + 'client_a'
OTHER_CLIENT = P + 'client_b'

# account_uid: (account_root, account_type, role)
USERS = {
    P + 'staff': ('engine', 'inhouse', 'super_admin'),
    P + 'staff_noperm': ('engine', 'inhouse', 'rtst_no_such_role'),
    P + 'admin': (CLIENT, 'client', 'admin'),
    P + 'op1': (CLIENT, 'client', 'client_operator'),
    P + 'op2': (CLIENT, 'client', 'client_operator'),
    P + 'viewer': (CLIENT, 'client', 'client_viewer'),
    P + 'tracker': (CLIENT, 'client', 'customer_tracker'),
    P + 'other_admin': (OTHER_CLIENT, 'client', 'admin'),
}

Z_A, Z_B, Z_C, Z_OTHER, Z_DOOMED = (P + 'z_a', P + 'z_b', P + 'z_c', P + 'z_other', P + 'z_doomed')
G_A, G_B = P + 'g_a', P + 'g_b'
E_OP2, E_OP1, E_OP1_B = P + 'e_op2', P + 'e_op1', P + 'e_op1_b'
ALL_ZONES = {Z_A, Z_B, Z_C, Z_DOOMED}


def _db():
    import psycopg2
    return psycopg2.connect(TEST_DB)


def _run_sql(cur, name):
    with open(os.path.join(MIGRATIONS, name), encoding='utf-8') as fh:
        cur.execute(fh.read())


def _wipe(cur):
    cur.execute("DELETE FROM dll_resource_items WHERE resource_uid IN "
                "(SELECT resource_uid FROM dll_resources WHERE account_root LIKE %s)", (P + '%',))
    cur.execute("DELETE FROM dll_object_access WHERE subject_uid LIKE %s OR account_root LIKE %s",
                (P + '%', P + '%'))
    cur.execute("DELETE FROM dll_resources WHERE account_root LIKE %s", (P + '%',))
    cur.execute("DELETE FROM dll_geozones WHERE geozone_uid LIKE %s", (P + '%',))
    cur.execute("DELETE FROM dll_geozone_groups WHERE group_uid LIKE %s", (P + '%',))
    cur.execute("DELETE FROM dll_device_events WHERE event_local_uid LIKE %s", (P + '%',))
    cur.execute("DELETE FROM dll_access_relay WHERE account_root LIKE %s OR account_uid LIKE %s "
                "OR log_username LIKE %s", (P + '%', P + '%', P + '%'))
    cur.execute("DELETE FROM dll_client_accounts WHERE client_uid LIKE %s OR client_name LIKE %s",
                (P + '%', 'RTST%'))


def _seed(cur):
    for uid, name in ((CLIENT, 'RTST Transport'), (OTHER_CLIENT, 'RTST Other')):
        cur.execute("INSERT INTO dll_client_accounts (client_uid, client_name, client_email, "
                    "date_created, created_by_who, parent_account) VALUES (%s,%s,%s,%s,%s,%s)",
                    (uid, name, uid + '@example.invalid', '2026-10-02', P + 'staff', P + 'staff'))
    for uid, (root, account_type, role) in USERS.items():
        cur.execute("INSERT INTO dll_access_relay (account_root, account_uid, account_type, "
                    "account_clearance, access_status, date_created, email, created_by, "
                    "log_username, log_password, display_name) "
                    "VALUES (%s,%s,%s,%s,'active','2026-10-02',%s,%s,%s,'x',%s)",
                    (root, uid, account_type, role, uid + '@example.invalid', P + 'staff',
                     uid, uid.replace(P, '').title()))
    ring = json.dumps([[32.58, 0.31], [32.59, 0.31], [32.59, 0.32], [32.58, 0.31]])
    for uid, owner in ((Z_A, CLIENT), (Z_B, CLIENT), (Z_C, CLIENT), (Z_DOOMED, CLIENT),
                       (Z_OTHER, OTHER_CLIENT)):
        cur.execute("INSERT INTO dll_geozones (geozone_uid, geozone_name, geozone_description, "
                    "geozone_points, geozone_owner, date_created) VALUES (%s,%s,'test',%s,%s,'2026-10-02')",
                    (uid, uid, ring, owner))
    for uid in (G_A, G_B):
        cur.execute("INSERT INTO dll_geozone_groups VALUES (%s,%s,'test',%s,'2026-10-02')",
                    (uid, uid, CLIENT))
    for uid, owner in ((E_OP2, P + 'op2'), (E_OP1, P + 'op1'), (E_OP1_B, P + 'op1')):
        cur.execute("INSERT INTO dll_device_events VALUES (%s,%s,'test','speed_threshold','80',"
                    "'2026-10-02',%s,'0','[\"in_app\"]','','')", (uid, uid, owner))


@unittest.skipUnless(TEST_DB, 'set RESOURCES_TEST_DATABASE_URL to a throwaway database')
class ResourcesTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        if TEST_DB.rstrip('/').split('/')[-1].split('?')[0] == 'narva_dbl':
            raise RuntimeError('Refusing to run against the production database.')
        from endpoints import Sentinel_Fleet
        from endpoints.jwt_utils import create_access_token
        cls.app = Sentinel_Fleet()
        cls.app.config['db_link'] = TEST_DB
        cls.app.config['TESTING'] = True
        cls.client = cls.app.test_client()
        cls.make_token = staticmethod(create_access_token)
        cls.tokens = {uid: create_access_token(uid, role, account_type, root)
                      for uid, (root, account_type, role) in USERS.items()}
        conn = _db()
        with conn, conn.cursor() as cur:
            _run_sql(cur, '045_resources.sql')
            _run_sql(cur, '065_default_resources.sql')
            _wipe(cur)
            _seed(cur)
            _run_sql(cur, '065_default_resources.sql')     # the rollout, for these clients
        conn.close()

    @classmethod
    def tearDownClass(cls):
        conn = _db()
        with conn, conn.cursor() as cur:
            _wipe(cur)
        conn.close()

    # ── helpers ──────────────────────────────────────────────────────────────
    def call(self, method, path, who, body=None, token=None):
        tok = token or (self.tokens[who] if who else None)
        headers = {'Authorization': 'Bearer ' + tok} if tok else {}
        kwargs = {'headers': headers}
        if body is not None:
            kwargs['json'] = {'data': body}
        res = getattr(self.client, method)(path, **kwargs)
        return res.status_code, res.get_json()

    def ok(self, method, path, who, body=None, token=None):
        code, out = self.call(method, path, who, body, token)
        self.assertLess(code, 300, f'{method.upper()} {path} as {who}: {code} {out}')
        return out['data']

    def denied(self, method, path, who, body=None, code=403):
        got, out = self.call(method, path, who, body)
        self.assertEqual(got, code, f'{method.upper()} {path} as {who}: expected {code}, got {got} {out}')
        return out

    def zones(self, who):
        code, out = self.call('get', f'/geozones/{CLIENT}/list/client/load', who)
        if code == 400 and out['message'] == 'No Geozones Found':
            return {}
        self.assertEqual(code, 200, out)
        return {z['geozone_uid']: z for z in out['data']}

    def groups(self, who):
        return {g['group_uid']: g for g in self.ok('get', f'/geozones/groups/{CLIENT}/list', who)}

    def rules(self, who, owner=None):
        code, out = self.call('post', '/events/getall', who,
                              {'load_level': 'usri', 'owner_uid': owner or who})
        if code == 400 and out['message'] == 'No Events Found':
            return {}
        self.assertEqual(code, 200, out)
        return {e['event_uid']: e for e in out['data']}

    def default_uid(self, client=CLIENT):
        return self.ok('get', f'/resources/admin/clients/{client}/catalog', P + 'staff')['default_resource_uid']

    def user_tags(self, user):
        data = self.ok('get', f'/resources/admin/users/{user}/access', P + 'staff')
        return {r['resource_uid']: r['access_level'] for r in data['resources'] if r['access_level']}

    def set_user_tags(self, user, tags):
        self.ok('put', f'/resources/admin/users/{user}/access', P + 'staff',
                {'access': [{'resource_uid': r, 'access_level': lvl} for r, lvl in tags.items()]})

    def make_resource(self, name, items=(), access=()):
        uid = self.ok('post', '/resources/admin/create', P + 'staff',
                      {'client_uid': CLIENT, 'resource_name': name,
                       'resource_description': 'test'})['resource_uid']
        self.ok('put', f'/resources/admin/{uid}/items', P + 'staff',
                {'items': [{'item_type': t, 'item_uid': u} for t, u in items]})
        if access:
            self.ok('put', f'/resources/admin/{uid}/access', P + 'staff',
                    {'access': [{'account_uid': u, 'access_level': lvl} for u, lvl in access]})
        return uid

    def drop_resource(self, uid):
        self.ok('delete', f'/resources/admin/{uid}/delete', P + 'staff')

    def reset_tags(self):
        """Back to the rollout state: every team member on Default with manage."""
        d = self.default_uid()
        for u in (P + 'admin', P + 'op1', P + 'op2', P + 'viewer', P + 'tracker'):
            self.set_user_tags(u, {d: 'manage'})

    def setUp(self):
        self.reset_tags()

    # ── rollout and Default ──────────────────────────────────────────────────

    def test_rollout_gives_every_client_a_default_and_tags_every_user(self):
        cat = self.ok('get', f'/resources/admin/clients/{CLIENT}/catalog', P + 'staff')
        d = cat['default_resource_uid']
        listed = self.ok('get', f'/resources/admin/clients/{CLIENT}/list', P + 'staff')
        self.assertEqual(listed[0]['resource_uid'], d)
        self.assertTrue(listed[0]['is_default'])
        self.assertEqual(listed[0]['resource_name'], 'Default')
        self.assertEqual(listed[0]['item_count'], 4 + 2 + 3)       # zones + groups + rules
        for kind in ('geozone', 'geozone_group', 'event_rule'):
            for e in cat['elements'][kind]:
                self.assertEqual(e['resource_uid'], d, e)
                self.assertTrue(e['resource_is_default'])
        self.assertTrue(self.default_uid(OTHER_CLIENT))
        conn = _db()
        with conn, conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM dll_access_relay u WHERE u.account_root = %s "
                        "AND NOT EXISTS (SELECT 1 FROM dll_object_access a WHERE a.object_uid = %s "
                        "AND a.subject_uid = u.account_uid AND a.access_level = 'manage' "
                        "AND a.is_deleted = FALSE)", (CLIENT, d))
            self.assertEqual(cur.fetchone()[0], 0)                  # every user is on Default
        conn.close()
        zones = self.zones(P + 'op1')
        self.assertEqual(set(zones), ALL_ZONES)
        self.assertTrue(zones[Z_A]['resource_is_default'])
        self.assertEqual(zones[Z_A]['resource_name'], 'Default')

    def test_default_cannot_be_deleted_or_emptied(self):
        d = self.default_uid()
        out = self.denied('delete', f'/resources/admin/{d}/delete', P + 'staff', code=409)
        self.assertIn("can't be deleted", out['message'])
        out = self.denied('put', f'/resources/admin/{d}/items', P + 'staff', {'items': []}, code=400)
        self.assertIn('put in another resource', out['message'])
        self.ok('put', f'/resources/admin/{d}/update', P + 'staff',
                {'resource_name': 'Everything', 'resource_description': 'renamed'})
        self.ok('put', f'/resources/admin/{d}/update', P + 'staff',
                {'resource_name': 'Default', 'resource_description': 'back'})

    def test_moving_elements_in_and_back_to_default(self):
        d = self.default_uid()
        r = self.make_resource('Move Test', items=[('geozone', Z_A), ('event_rule', E_OP2)])
        try:
            detail = self.ok('get', f'/resources/admin/{d}/details', P + 'staff')
            self.assertNotIn(Z_A, {i['uid'] for i in detail['items']['geozone']})
            current = [{'item_type': k, 'item_uid': i['uid']} for k, v in detail['items'].items() for i in v]
            moved = self.ok('put', f'/resources/admin/{d}/items', P + 'staff',
                            {'items': current + [{'item_type': 'geozone', 'item_uid': Z_A}]})
            self.assertEqual([m['from_resource'] for m in moved['moved']], ['Move Test'])
            self.assertEqual(self.ok('get', f'/resources/admin/{r}/details', P + 'staff')['items']['geozone'], [])
        finally:
            self.drop_resource(r)

    def test_new_client_and_new_users_start_on_default(self):
        cid = None
        try:
            self.ok('post', '/clients/create', P + 'staff',
                    {'client_name': 'RTST New Client', 'client_email': 'new@example.invalid',
                     'client_owner': P + 'staff'})
            conn = _db()
            with conn, conn.cursor() as cur:
                cur.execute("SELECT client_uid FROM dll_client_accounts WHERE client_name = 'RTST New Client'")
                cid = cur.fetchone()[0]
                cur.execute("SELECT resource_name FROM dll_resources WHERE account_root = %s "
                            "AND is_default AND NOT is_deleted", (cid,))
                self.assertEqual(cur.fetchone()[0], 'Default')
            conn.close()
            # a team member added by the client's admin
            added = self.ok('post', '/team/members', P + 'admin',
                            {'display_name': 'Rtst Newbie', 'username': P + 'newbie',
                             'email': 'newbie@example.invalid', 'password': 'Sup3r-secret!',
                             'role': 'client_operator'})
            self.assertEqual(self.user_tags(added['account_uid']), {self.default_uid(): 'manage'})
        finally:
            conn = _db()
            with conn, conn.cursor() as cur:
                cur.execute("DELETE FROM dll_object_access WHERE account_root = %s", (cid or '-',))
                cur.execute("DELETE FROM dll_resources WHERE account_root = %s", (cid or '-',))
                cur.execute("DELETE FROM dll_client_accounts WHERE client_uid = %s", (cid or '-',))
            conn.close()

    def test_tag_new_user_hook(self):
        from endpoints.resources import tag_new_user
        conn = _db()
        with conn, conn.cursor() as cur:
            cur.execute("INSERT INTO dll_access_relay (account_root, account_uid, account_type, "
                        "account_clearance, access_status, log_username, display_name) "
                        "VALUES (%s, %s, 'client', 'client_viewer', 'active', %s, 'Hook')",
                        (CLIENT, P + 'hooked', P + 'hooked'))
            with self.app.app_context():
                tag_new_user(cur, CLIENT, P + 'hooked', P + 'staff')
                tag_new_user(cur, 'engine', P + 'staff_noperm', P + 'staff')   # staff: no-op
        conn.close()
        self.assertEqual(self.user_tags(P + 'hooked'), {self.default_uid(): 'manage'})
        self.assertFalse(self.ok('get', f'/resources/admin/users/{P}staff_noperm/access',
                                 P + 'staff')['resources'])

    # ── strict tagging ───────────────────────────────────────────────────────

    def test_users_only_see_their_resources(self):
        d = self.default_uid()
        r = self.make_resource('North', items=[('geozone', Z_A), ('geozone_group', G_A),
                                               ('event_rule', E_OP2)])
        try:
            # op1 on Default only: sees Default's elements, not North's
            zones = self.zones(P + 'op1')
            self.assertEqual(set(zones), ALL_ZONES - {Z_A})
            self.assertNotIn(G_A, self.groups(P + 'op1'))
            self.assertNotIn(E_OP2, self.rules(P + 'op1'))
            self.denied('get', f'/geozones/{Z_A}/details', P + 'op1')
            # op1 on North only (view): sees North's, not Default's, keeps their own rules
            self.set_user_tags(P + 'op1', {r: 'view'})
            zones = self.zones(P + 'op1')
            self.assertEqual(set(zones), {Z_A})
            self.assertEqual(zones[Z_A]['resource_access'], 'view')
            self.assertFalse(zones[Z_A]['resource_is_default'])
            self.assertEqual(set(self.groups(P + 'op1')), {G_A})
            rules = self.rules(P + 'op1')
            self.assertEqual(set(rules), {E_OP2, E_OP1, E_OP1_B})       # shared + own
            self.assertEqual(rules[E_OP2]['resource_access'], 'view')
            self.assertEqual(rules[E_OP1]['resource_access'], 'manage')  # creator keeps
            self.denied('get', f'/geozones/{Z_B}/details', P + 'op1')
            for method, path, body in (
                ('put', f'/geozones/{Z_A}/update', {'new_geozone_name': 'x'}),
                ('delete', f'/geozones/{Z_A}/delete', None),
                ('post', f'/geozones/{Z_A}/attach', {'devices': []}),
                ('put', f'/geozones/groups/{G_A}/update', {'group_name': 'x'}),
                ('post', f'/events/{E_OP2}/update', {'event_name': 'x'}),
                ('post', f'/devices/events/{E_OP2}/attach', {'device_list': []}),
            ):
                self.assertIn('view-only', self.denied(method, path, P + 'op1', body)['message'])
            mine = self.ok('get', '/resources/mine', P + 'op1')
            self.assertTrue(mine['restricted'])
            self.assertEqual([(x['resource_uid'], x['access']) for x in mine['resources']], [(r, 'view')])
            self.assertEqual(mine['resources'][0]['items']['geozone'], [Z_A])
            # both resources, manage on North
            self.set_user_tags(P + 'op1', {d: 'manage', r: 'manage'})
            self.assertEqual(set(self.zones(P + 'op1')), ALL_ZONES)
            self.ok('put', f'/geozones/groups/{G_A}/update', P + 'op1',
                    {'group_name': 'renamed by op1', 'group_description': ''})
        finally:
            self.drop_resource(r)

    def test_untagged_user_sees_only_their_own(self):
        self.set_user_tags(P + 'op1', {})
        self.assertEqual(self.zones(P + 'op1'), {})
        self.assertEqual(self.groups(P + 'op1'), {})
        self.assertEqual(set(self.rules(P + 'op1')), {E_OP1, E_OP1_B})
        self.denied('get', f'/geozones/{Z_B}/details', P + 'op1')
        mine = self.ok('get', '/resources/mine', P + 'op1')
        self.assertEqual(mine['resources'], [])

    def test_customer_tracker_is_limited_by_tags(self):
        r = self.make_resource('Tracker Check', items=[('geozone', Z_A)])
        try:
            self.assertFalse(self.ok('get', f'/resources/admin/users/{P}tracker/access',
                                     P + 'staff')['sees_everything'])
            self.assertEqual(set(self.zones(P + 'tracker')), ALL_ZONES - {Z_A})
            self.set_user_tags(P + 'tracker', {r: 'view'})
            self.assertEqual(set(self.zones(P + 'tracker')), {Z_A})
            self.assertTrue(self.ok('get', '/resources/mine', P + 'tracker')['restricted'])
        finally:
            self.drop_resource(r)

    def test_view_on_default(self):
        self.set_user_tags(P + 'viewer', {self.default_uid(): 'view'})
        zones = self.zones(P + 'viewer')
        self.assertEqual(set(zones), ALL_ZONES)
        self.assertTrue(all(z['resource_access'] == 'view' for z in zones.values()))
        self.denied('delete', f'/geozones/{Z_B}/delete', P + 'viewer')
        self.ok('get', f'/geozones/{Z_B}/details', P + 'viewer')

    def test_admin_sees_everything_without_tags(self):
        r = self.make_resource('Admin Check', items=[('geozone', Z_C), ('event_rule', E_OP2)])
        try:
            self.set_user_tags(P + 'admin', {})
            zones = self.zones(P + 'admin')
            self.assertEqual(set(zones), ALL_ZONES)
            self.assertEqual(zones[Z_C]['resource_name'], 'Admin Check')
            self.assertEqual(set(self.rules(P + 'admin')), {E_OP2, E_OP1, E_OP1_B})  # whole team
            mine = self.ok('get', '/resources/mine', P + 'admin')
            self.assertFalse(mine['restricted'])
            self.assertEqual({x['resource_uid'] for x in mine['resources']}, {self.default_uid(), r})
            self.assertTrue(mine['resources'][0]['is_default'])
        finally:
            self.drop_resource(r)

    def test_deleting_a_resource_returns_elements_to_default(self):
        r = self.make_resource('Temporary', items=[('geozone', Z_A)], access=[(P + 'op2', 'manage')])
        self.assertNotIn(Z_A, self.zones(P + 'op1'))
        self.drop_resource(r)
        zones = self.zones(P + 'op1')
        self.assertIn(Z_A, zones)
        self.assertTrue(zones[Z_A]['resource_is_default'])
        self.assertNotIn(r, self.user_tags(P + 'op2'))
        self.denied('get', f'/resources/admin/{r}/details', P + 'staff', code=404)

    def test_creator_keeps_own_element_anywhere(self):
        r = self.make_resource('Elsewhere', items=[('event_rule', E_OP1_B)], access=[(P + 'op2', 'view')])
        try:
            self.assertEqual(self.rules(P + 'op1')[E_OP1_B]['resource_access'], 'manage')
            self.ok('get', f'/events/{E_OP1_B}/details', P + 'op1')
            self.assertEqual(self.rules(P + 'op2', owner=P + 'op2')[E_OP1_B]['resource_access'], 'view')
            self.assertNotIn(E_OP1_B, self.rules(P + 'viewer', owner=P + 'op1'))
        finally:
            self.drop_resource(r)

    def test_new_elements_land_in_default(self):
        r = self.make_resource('Only This', access=[(P + 'op2', 'manage')])
        try:
            self.set_user_tags(P + 'op2', {r: 'manage'})
            self.set_user_tags(P + 'viewer', {self.default_uid(): 'view'})
            self.ok('post', '/geozones/groups/create', P + 'op1',
                    {'group_name': 'rtst fresh group', 'group_owner': CLIENT})
            fresh = [g for g in self.groups(P + 'viewer').values() if g['group_name'] == 'rtst fresh group']
            self.assertEqual(len(fresh), 1)
            self.assertTrue(fresh[0]['resource_is_default'])
            self.assertNotIn(fresh[0]['group_uid'], self.groups(P + 'op2'))   # op2 isn't on Default
        finally:
            conn = _db()
            with conn, conn.cursor() as cur:
                cur.execute("DELETE FROM dll_geozone_groups WHERE group_name = 'rtst fresh group'")
            conn.close()
            self.drop_resource(r)

    # ── staff side (CMS) ─────────────────────────────────────────────────────

    def test_staff_create_validation(self):
        uid = self.make_resource('Depot North')
        try:
            out = self.denied('post', '/resources/admin/create', P + 'staff',
                              {'client_uid': CLIENT, 'resource_name': 'depot north'}, code=409)
            self.assertIn('already has a resource', out['message'])
            self.denied('post', '/resources/admin/create', P + 'staff',
                        {'client_uid': CLIENT, 'resource_name': 'x'}, code=400)
            self.denied('post', '/resources/admin/create', P + 'staff',
                        {'client_uid': P + 'nobody', 'resource_name': 'Valid name'}, code=404)
            self.denied('put', f'/resources/admin/{uid}/update', P + 'staff',
                        {'resource_name': 'default'}, code=409)
            self.ok('put', f'/resources/admin/{uid}/update', P + 'staff',
                    {'resource_name': 'Depot North Renamed', 'resource_description': 'new'})
            self.assertEqual(self.ok('get', f'/resources/admin/{uid}/details', P + 'staff')['resource_name'],
                             'Depot North Renamed')
        finally:
            self.drop_resource(uid)

    def test_staff_routes_are_closed_to_others(self):
        for path in (f'/resources/admin/clients/{CLIENT}/list',
                     f'/resources/admin/clients/{CLIENT}/catalog',
                     f'/resources/admin/users/{P}op1/access'):
            self.denied('get', path, P + 'admin')
            self.denied('get', path, P + 'op1')
            self.denied('get', path, P + 'staff_noperm')
            self.denied('get', path, None, code=401)
        self.denied('put', f'/resources/admin/users/{P}op1/access', P + 'admin', {'access': []})

    def test_user_tag_endpoints(self):
        d = self.default_uid()
        r = self.make_resource('Tag Test')
        other_default = self.default_uid(OTHER_CLIENT)
        try:
            data = self.ok('get', f'/resources/admin/users/{P}op1/access', P + 'staff')
            self.assertEqual(data['client_uid'], CLIENT)
            self.assertFalse(data['sees_everything'])
            self.assertEqual([x['resource_uid'] for x in data['resources']][0], d)
            self.assertTrue(self.ok('get', f'/resources/admin/users/{P}admin/access',
                                    P + 'staff')['sees_everything'])
            self.set_user_tags(P + 'op1', {d: 'view', r: 'manage'})
            self.assertEqual(self.user_tags(P + 'op1'), {d: 'view', r: 'manage'})
            out = self.denied('put', f'/resources/admin/users/{P}op1/access', P + 'staff',
                              {'access': [{'resource_uid': other_default, 'access_level': 'view'}]}, code=400)
            self.assertIn("own client's", out['message'])
            self.denied('put', f'/resources/admin/users/{P}op1/access', P + 'staff',
                        {'access': [{'resource_uid': d, 'access_level': 'owner'}]}, code=400)
            self.denied('get', f'/resources/admin/users/{P}nobody/access', P + 'staff', code=404)
            # the resource-side view of the same tags agrees
            grants = {a['account_uid']: a['access_level'] for a in
                      self.ok('get', f'/resources/admin/{r}/details', P + 'staff')['access']}
            self.assertEqual(grants, {P + 'op1': 'manage'})
        finally:
            self.drop_resource(r)

    def test_access_validation(self):
        uid = self.make_resource('Access Rules')
        try:
            out = self.denied('put', f'/resources/admin/{uid}/access', P + 'staff',
                              {'access': [{'account_uid': P + 'other_admin', 'access_level': 'view'}]},
                              code=400)
            self.assertIn("client's own users", out['message'])
            self.ok('put', f'/resources/admin/{uid}/access', P + 'staff',
                    {'access': [{'account_uid': P + 'op1', 'access_level': 'view'},
                                {'account_uid': P + 'op2', 'access_level': 'manage'}]})
            self.ok('put', f'/resources/admin/{uid}/access', P + 'staff',
                    {'access': [{'account_uid': P + 'op1', 'access_level': 'manage'}]})
            grants = {a['account_uid']: a['access_level'] for a in
                      self.ok('get', f'/resources/admin/{uid}/details', P + 'staff')['access']}
            self.assertEqual(grants, {P + 'op1': 'manage'})
        finally:
            self.drop_resource(uid)

    def test_items_validation(self):
        r = self.make_resource('Items Check')
        try:
            out = self.denied('put', f'/resources/admin/{r}/items', P + 'staff',
                              {'items': [{'item_type': 'geozone', 'item_uid': Z_OTHER}]}, code=400)
            self.assertIn("not this client's", out['message'])
            self.denied('put', f'/resources/admin/{r}/items', P + 'staff',
                        {'items': [{'item_type': 'poi', 'item_uid': Z_A}]}, code=400)
            self.denied('put', f'/resources/admin/{r}/items', P + 'staff', {'items': 'nope'}, code=400)
        finally:
            self.drop_resource(r)

    def test_other_client_and_staff(self):
        self.denied('get', f'/geozones/{CLIENT}/list/client/load', P + 'other_admin')
        self.denied('get', f'/geozones/{Z_A}/details', P + 'other_admin')
        self.assertNotIn(self.default_uid(),
                         {x['resource_uid'] for x in self.ok('get', '/resources/mine', P + 'other_admin')['resources']})
        self.assertEqual(set(self.zones(P + 'staff')), ALL_ZONES)
        mine = self.ok('get', '/resources/mine', P + 'staff')
        self.assertEqual((mine['restricted'], mine['resources']), (False, []))

    def test_deleted_element_leaves_resource(self):
        r = self.make_resource('Pruning', items=[('geozone', Z_DOOMED)], access=[(P + 'op1', 'manage')])
        try:
            self.ok('delete', f'/geozones/{Z_DOOMED}/delete', P + 'op1')
            self.assertEqual(self.ok('get', f'/resources/admin/{r}/details', P + 'staff')['items']['geozone'], [])
        finally:
            self.drop_resource(r)
            conn = _db()
            with conn, conn.cursor() as cur:       # later tests expect it
                cur.execute("INSERT INTO dll_geozones (geozone_uid, geozone_name, geozone_description, "
                            "geozone_points, geozone_owner, date_created) VALUES (%s,%s,'test','[]',%s,"
                            "'2026-10-02') ON CONFLICT DO NOTHING", (Z_DOOMED, Z_DOOMED, CLIENT))
            conn.close()


if __name__ == '__main__':
    unittest.main()
