"""Open real error details and close them before continuing the owning workflow."""
from contextlib import contextmanager


@contextmanager
def notice_details(page, notice):
    notice.get_by_role('button', name='상세 보기', exact=True).click()
    dialog=page.get_by_role('dialog', name='오류 상세', exact=True)
    dialog.wait_for(state='visible')
    try:
        yield dialog
    finally:
        if dialog.count():
            dialog.get_by_role('button', name='닫기', exact=True).click()
