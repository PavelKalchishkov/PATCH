from unittest.mock import Mock, call

from django.test import RequestFactory, SimpleTestCase

from PATCH.pagination import paginate, paginate_sql


class PaginationTests(SimpleTestCase):
    def setUp(self):
        self.requests = RequestFactory()

    def test_links_keep_filters_and_the_other_list_page(self):
        request = self.requests.get("/?tab=damages&zone=2&zone=4&page=3&older_page=2")
        page = paginate(request, range(75), parameter="older_page", per_page=20)

        self.assertEqual(list(page), list(range(20, 40)))
        self.assertEqual(page.previous_url, "?tab=damages&zone=2&zone=4&page=3&older_page=1")
        self.assertEqual(page.next_url, "?tab=damages&zone=2&zone=4&page=3&older_page=3")

    def test_numbered_links_keep_filters_and_elide_long_ranges(self):
        request = self.requests.get("/?tab=damages&zone=2&zone=4&page=3&older_page=10")
        page = paginate(request, range(500), parameter="older_page")

        self.assertEqual([number for number, _url in page.numbered_links], [1, None, 9, 10, 11, None, 20])
        self.assertEqual(page.numbered_links[-1][1], "?tab=damages&zone=2&zone=4&page=3&older_page=20")

    def test_sql_limits_the_rows_using_the_effective_page(self):
        cursor = Mock()
        cursor.fetchone.return_value = (52,)
        cursor.fetchall.return_value = [("a",), ("b",)]
        request = self.requests.get("/?page=99")

        page = paginate_sql(
            request, cursor,
            count_sql="SELECT count(*) FROM reports WHERE zone = %s", count_params=(3,),
            rows_sql="SELECT id FROM reports WHERE zone = %s ORDER BY id", rows_params=(3,),
        )

        self.assertEqual((page.number, page.start_index(), list(page)), (3, 51, [("a",), ("b",)]))
        self.assertEqual(cursor.execute.call_args_list, [
            call("SELECT count(*) FROM reports WHERE zone = %s", (3,)),
            call("SELECT id FROM reports WHERE zone = %s ORDER BY id LIMIT %s OFFSET %s", (3, 25, 50)),
        ])

    def test_invalid_page_and_empty_list(self):
        request = self.requests.get("/?page=invalid")
        page = paginate(request, [])
        self.assertEqual(page.number, 1)
        self.assertFalse(page.has_other_pages())
