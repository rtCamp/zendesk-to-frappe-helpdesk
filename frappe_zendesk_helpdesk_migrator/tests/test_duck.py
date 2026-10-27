"""How a query written for PostgreSQL and psycopg2 is read on a pulled DuckDB file (source/duck.py)."""

from frappe.tests import UnitTestCase
from psycopg2 import sql

from frappe_zendesk_helpdesk_migrator.zendesk_migration.source.duck import translate


class TestTranslate(UnitTestCase):
    def test_placeholders_become_duckdbs_as_psycopg2_reads_them(self):
        self.assertEqual(translate("id = %s AND name LIKE 'a%%'", True), "id = ? AND name LIKE 'a%'")
        self.assertEqual(translate("name LIKE 'a%%'", False), "name LIKE 'a%%'")  # Without parameters, %% stays.
        self.assertEqual(translate("id = %(id)s", True), "id = $id")

    def test_json_paths_are_read_whole(self):
        self.assertEqual(translate("f.value->>'id' = ANY(%s)", True), "(f.value->>'id') = ANY(?)")
        self.assertEqual(translate("j->'a'->>0 = 'x'", False), "(j->'a'->>0) = 'x'")
        quoted = sql.SQL("{}->>'k' = 1").format(sql.Identifier("t", "col"))
        self.assertEqual(translate(quoted, False), '("t"."col"->>\'k\') = 1')

    def test_postgresql_spellings(self):
        self.assertEqual(translate("NULL::jsonb, NULL::tid", False), "NULL::JSON, NULL::BIGINT")
        self.assertEqual(
            translate("role IN (convert_from(decode('6167656e74', 'hex'), 'UTF8'))", False),
            "role IN (decode(from_hex('6167656e74')))",
        )
        self.assertEqual(translate("x ~ '^a$'", False), "x ~ ('(?s).*(?:' || '^a$' || ').*')")
        self.assertEqual(translate("x !~ %s", True), "x !~ ('(?s).*(?:' || ? || ').*')")

    def test_a_literals_text_is_never_rewritten(self):
        text = "'it''s ~ ''x''::jsonb, a->>''b'''"
        self.assertEqual(translate(f"SELECT {text}", False), f"SELECT {text}")
