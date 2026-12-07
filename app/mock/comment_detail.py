"""App-scoped single-comment GET missing from the bundled Jira820 routes."""
from fastapi.responses import JSONResponse


def install_comment_detail(app):
    @app.get('/rest/api/2/issue/{key}/comment/{cid}')
    def comment(key: str, cid: str):
        store = app.state.store
        issue = store.get_issue(key)
        for index, row in enumerate(issue.get('comments', [])):
            if str(row.get('id') or 10000 + index) == cid:
                return store.serializer.comment_obj(key, index, row)
        return JSONResponse({'errorMessages': ['Comment does not exist'], 'errors': {}}, status_code=404)
