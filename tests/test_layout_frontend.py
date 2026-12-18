import unittest

import test_web_frontend as frontend_helpers
import test_workflow_frontend as workflow_helpers


class ReflowFrontendTests(unittest.TestCase):
    setUpClass = classmethod(frontend_helpers.WebFrontendTests.setUpClass.__func__)
    tearDownClass = classmethod(frontend_helpers.WebFrontendTests.tearDownClass.__func__)
    def setUp(self):
        workflow_helpers.WorkflowFrontendTests.setUp(self)
        self.page.set_default_timeout(8000)

    tearDown = workflow_helpers.WorkflowFrontendTests.tearDown

    def test_full_reflow_stays_on_origin_tab_and_never_starts_batch(self):
        page = self.page
        page.evaluate("""() => {
          window.pywebview.api.full_reflow_saved = (folder,id) => {
            calls.push(['full_reflow_saved',folder,id]);
            return new Promise(resolve => window.finishReflow = () => resolve({ok:true,data:{cancelled:false,pages:2,succeeded:1,failed:0,output:'D:/preview'}}));
          };
        }""")
        page.locator('#output-folder').fill('D:/book-A')
        page.locator('#full-reflow-saved').click()
        page.wait_for_function("calls.some(c => c[0] === 'full_reflow_saved')")
        self.assertEqual(page.evaluate("calls.find(c => c[0] === 'full_reflow_saved').slice(1)"), ['D:/book-A','book-1'])
        self.assertTrue(page.locator('#full-reflow-saved').is_disabled())
        page.locator('#tab-book-2').click()
        page.evaluate('finishReflow()')
        page.wait_for_timeout(100)
        self.assertEqual(page.locator('#full-reflow-status').inner_text(), '')
        page.locator('#tab-book-1').click()
        self.assertIn('2 trang', page.locator('#full-reflow-status').inner_text())
        self.assertFalse(page.evaluate("calls.some(c => c[0] === 'start_batch' || c[0] === 'save_settings')"))
        self.assertEqual(self.errors, [])

    def test_full_reflow_error_restores_controls(self):
        page = self.page
        page.evaluate("window.pywebview.api.full_reflow_saved = async () => ({ok:false,error:'Missing saved math evidence'})")
        page.locator('#full-reflow-saved').click()
        page.wait_for_function("document.querySelector('#notice').textContent.includes('Missing saved math evidence')")
        self.assertFalse(page.locator('#full-reflow-saved').is_disabled())
        self.assertEqual(self.errors, [])


if __name__ == '__main__':
    unittest.main()
