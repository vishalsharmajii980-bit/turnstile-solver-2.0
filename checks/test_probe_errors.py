"""Exercise the actual nested evaluation wrapper without external navigation.
AST extraction isolates error propagation; it does not run challenge logic.
"""
import ast
import asyncio
from pathlib import Path
import sys
import unittest
from unittest.mock import AsyncMock

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from app.lifecycle import bounded, BrowserOperationTimeout
from app.service import _classify_error


def extracted_wrapper(page):
    tree=ast.parse((ROOT/'app/solver.py').read_text())
    functions=[node for node in ast.walk(tree) if isinstance(node,ast.AsyncFunctionDef) and node.name=='_eval']
    assert len(functions)==1
    module=ast.Module(body=[functions[0]],type_ignores=[])
    env={'page':page,'bounded':bounded}
    exec(compile(ast.fix_missing_locations(module),'<actual-page-evaluation-wrapper>','exec'),env)
    return env['_eval']


class ProbeErrorTests(unittest.IsolatedAsyncioTestCase):
    async def test_valid_results_unchanged(self):
        for result in [True,False,{'x':10,'y':20},'local-agent',None]:
            with self.subTest(result=result):
                page=type('Page',(),{})()
                page.evaluate=AsyncMock(return_value=result)
                self.assertEqual(await extracted_wrapper(page)('local-expression'),result)

    async def test_navigation_error_not_hidden_or_labelled_as_hang(self):
        original=RuntimeError('Execution context was destroyed, most likely because of a navigation')
        page=type('Page',(),{})()
        page.evaluate=AsyncMock(side_effect=original)
        with self.assertRaises(RuntimeError) as caught:
            await extracted_wrapper(page)('local-expression')
        self.assertIs(caught.exception,original)
        self.assertEqual(_classify_error(caught.exception)[0],'navigation_interrupted')

    async def test_javascript_error_preserved(self):
        original=RuntimeError('ReferenceError: missing local variable')
        page=type('Page',(),{})()
        page.evaluate=AsyncMock(side_effect=original)
        with self.assertRaises(RuntimeError) as caught:
            await extracted_wrapper(page)('local-expression')
        self.assertIs(caught.exception,original)
        self.assertEqual(_classify_error(caught.exception)[0],'solver_error')

    async def test_real_deadline_keeps_probe_stage(self):
        page=type('Page',(),{})()
        async def hang(expression):
            await asyncio.Event().wait()
        page.evaluate=hang
        with self.assertRaises(BrowserOperationTimeout) as caught:
            await extracted_wrapper(page)('local-expression',cap=0.01)
        self.assertEqual(caught.exception.stage,'page_probe')
        self.assertEqual(_classify_error(caught.exception)[2],504)

    async def test_cancellation_propagates(self):
        page=type('Page',(),{})()
        page.evaluate=AsyncMock(side_effect=asyncio.CancelledError())
        with self.assertRaises(asyncio.CancelledError):
            await extracted_wrapper(page)('local-expression')

    async def test_generic_hung_replacement_removed_from_production_path(self):
        source=(ROOT/'app/solver.py').read_text()
        self.assertNotIn('raise RuntimeError("challenge probe evaluate hung")',source)
        self.assertIn('if not isinstance(is_challenge, bool):',source)


if __name__=='__main__':
    unittest.main(verbosity=2)
