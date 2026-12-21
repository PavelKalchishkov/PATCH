from django.core.paginator import Paginator


PAGE_SIZE = 25


def paginate(request, rows, *, parameter="page", per_page=None, number=None, query_params=None):
    page_number = request.GET.get(parameter) if number is None else number
    page = Paginator(rows, per_page or PAGE_SIZE).get_page(page_number)
    if page.has_other_pages():
        query = request.GET.copy()
        for key, value in (query_params or {}).items():
            query[key] = value

        def link_to(target):
            query[parameter] = target
            return f"?{query.urlencode()}"

        page.previous_number = page.previous_page_number() if page.has_previous() else None
        page.next_number = page.next_page_number() if page.has_next() else None
        page.previous_url = link_to(page.previous_number) if page.previous_number else ""
        page.next_url = link_to(page.next_number) if page.next_number else ""
        page.numbered_links = [
            (target, link_to(target)) if isinstance(target, int) else (None, "")
            for target in page.paginator.get_elided_page_range(page.number, on_each_side=1, on_ends=1)
        ]
    return page


def paginate_sql(request, cursor, *, count_sql, count_params, rows_sql, rows_params):
    cursor.execute(count_sql, count_params)
    page = paginate(request, range(cursor.fetchone()[0]))
    offset = (page.number - 1) * page.paginator.per_page
    cursor.execute(rows_sql + " LIMIT %s OFFSET %s", (*rows_params, page.paginator.per_page, offset))
    page.object_list = cursor.fetchall()
    return page
