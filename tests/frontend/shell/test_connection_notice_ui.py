"""One nonblocking connection strip across narrow ticket dialogs."""
from frontend.ticket_dialog.test_ticket_updates_ui import updates_dialog, static_server  # noqa: F401


def test_single_connection_strip_leaves_mobile_dialog_controls_accessible(updates_dialog):
    page, _state, _failed, expect = updates_dialog
    page.set_viewport_size({'width': 390, 'height': 844})
    page.clock.resume()
    page.get_by_role('button', name='티켓 열기', exact=True).click()
    page.evaluate("""async () => {
      const {createApp}=await import('/vendor/vue.esm-browser.prod.js');
      const {default:Login}=await import('/components/ui/LoginOverlay.js');
      const el=document.createElement('div');document.body.append(el);
      window.connection=createApp(Login,{ready:true}).mount(el);
      window.dispatchEvent(new CustomEvent('need-login',{detail:{silentFailed:true}}));
    }""")
    expect(page.locator('.connection-notice-host .stbanner')).to_have_count(1)
    expect(page.locator('.login-notice')).to_be_visible()
    page.wait_for_function("() => parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--connection-notice-height')) > 0")
    boxes = page.evaluate("""() => ({notice:document.querySelector('.login-notice').getBoundingClientRect().toJSON(),
      title:document.querySelector('.tkt-bar').getBoundingClientRect().toJSON(),width:innerWidth})""")
    assert boxes['notice']['right'] <= boxes['width'] and boxes['notice']['left'] >= 0
    assert boxes['title']['top'] >= boxes['notice']['bottom']
    page.locator('.tb-btn.close').click()
    expect(page.locator('.tkt-dlg')).to_have_count(0)
