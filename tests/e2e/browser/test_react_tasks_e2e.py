"""Real Chromium contracts for React task lists, details, plans, session integrations, and terminal rail."""

import os

import pytest
from playwright.sync_api import expect

from tests.e2e.browser.harness import BrowserHarness
from tests.e2e.browser.scenario_terminals import _start_terminal

pytestmark = [
    pytest.mark.browser,
    pytest.mark.timeout(120),
    pytest.mark.skipif(
        os.environ.get("WORKGATE_BROWSER_E2E") != "1", reason="Chromium E2E"
    ),
]


def test_react_task_session_inventories(
    browser_harness: BrowserHarness,
) -> None:
    harness = browser_harness
    harness.login()
    harness.wait_executor_online()
    page = harness.page
    assert page.evaluate(
        "typeof window.WorkgateReactTaskLists?.mount === 'function'"
    )

    task = harness.api(
        "POST",
        "/tools/task",
        body={"action": "create", "label": "react-lists-task"},
    )
    assert task["status"] == 200 and not task["payload"].get("isError"), task
    task_id = task["payload"]["structuredContent"]["result"]["task_id"]
    session = harness.api(
        "POST",
        "/tools/session_start",
        body={
            "executor_id": harness.executor_id,
            "task_id": task_id,
            "workdir": ".",
        },
    )
    assert session["status"] == 200 and not session["payload"].get("isError"), (
        session
    )
    session_id = session["payload"]["structuredContent"]["session_id"]

    page.goto(
        f"{harness.base_url}/ui?task_id={task_id}&session_id={session_id}#tasks"
    )
    expect(page.locator("#connection-state")).to_have_text("Connected")
    task_row = page.locator(f'#task-list .task-entry[data-task-id="{task_id}"]')
    session_row = page.locator(
        f'#session-list .session-entry[data-session-id="{session_id}"]'
    )
    expect(task_row).to_be_visible()
    expect(session_row).to_have_attribute("aria-current", "true")
    expect(task_row).to_have_attribute("aria-current", "true")
    expect(task_row.locator(".task-entry-heading strong")).to_have_text(
        "react-lists-task"
    )
    expect(session_row.locator(".executor-band-mark")).not_to_be_empty()
    page.locator("#task-tab-sessions").click()
    expect(session_row).to_be_visible()
    session_row.click()
    expect(session_row).to_have_attribute("aria-current", "true")
    page.locator("#task-list").evaluate(
        "el => { el.style.maxHeight = '65px'; el.scrollTop = 12; }"
    )
    task_row.focus()
    expect(task_row).to_be_focused()
    page.evaluate("""() => {
      window.__realTaskRow = document.activeElement;
      window.__taskInventoryMutationCount = 0;
      new MutationObserver(records => {
        for (const record of records) window.__taskInventoryMutationCount +=
          record.type === 'attributes' ? 1 : record.addedNodes.length + record.removedNodes.length;
      }).observe(document.getElementById('task-list'), {subtree:true, attributes:true, childList:true});
    }""")
    with page.expect_response(lambda r: "/api/ui/tasks?" in r.url):
        page.evaluate("() => document.getElementById('tasks-refresh').click()")
    expect(task_row).to_have_attribute("aria-current", "true")
    page.wait_for_timeout(120)
    expect(task_row).to_be_focused()
    assert task_row.evaluate("el => el === window.__realTaskRow")
    assert page.evaluate("window.__taskInventoryMutationCount") == 0

    # Independent mounts: task status, unattached/attached session records,
    # Executor name changes, disabled/retired rows and keyed focus/scroll.
    page.evaluate("""() => {
      const tasks = document.createElement('nav');
      tasks.id='react-tasks-contract';tasks.className='session-list';
      const sessions = document.createElement('nav');
      sessions.id='react-sessions-contract';sessions.className='task-session-list';
      document.getElementById('app-main').append(tasks, sessions);
      window.__taskClicks={task:[],unattached:[],session:[]};
      window.__taskView = window.WorkgateReactTaskLists.mount(tasks,sessions,{
        task:id=>window.__taskClicks.task.push(id),
        unattached:id=>window.__taskClicks.unattached.push(id),
        session:id=>window.__taskClicks.session.push(id),
      });
      window.__taskModel={
        tasks:[
          {id:'t-1',title:'Task A',status:'active',meta:'2 sessions (updated today)'},
          {id:'t-2',title:'Task B',status:'blocked',meta:'0 sessions (updated today)'},
          {id:'t-3',title:'Task C',status:'completed',meta:'1 session (updated yesterday)'}
        ],
        unattached:[
          {id:'u-1',title:'Detached (u-1)',meta:'available (today)',executor:'Spark',tooltip:'Detached — Spark'},
          {id:'u-2',title:'Old (u-2)',meta:'ended (yesterday)',executor:'DOM',tooltip:'Old — DOM'}
        ],selectedTaskId:'t-2',selectedSessionId:'',emptyMessage:'No matches'
      };
      window.__sessionModel={
        sessions:[
          {id:'s-1',title:'Attached session',meta:'available (today)',executor:'Spark',tooltip:'Attached — Spark'},
          {id:'s-2',title:'Ended session',meta:'ended (yesterday)',executor:'DOM',terminated:true,tooltip:'Ended — DOM'}
        ],selectedSessionId:'s-1',emptyMessage:'No sessions'
      };
      window.__taskView.renderTasks(window.__taskModel);
      window.__taskView.renderSessions(window.__sessionModel);
    }""")
    tasks = page.locator("#react-tasks-contract")
    sessions = page.locator("#react-sessions-contract")
    expect(tasks.locator(".task-entry")).to_have_count(3)
    expect(tasks.locator(".unattached-session-entry")).to_have_count(2)
    expect(sessions.locator(".session-entry")).to_have_count(2)
    expect(tasks.locator(".session-group-label")).to_have_text(
        "Unattached sessions"
    )
    expect(tasks.locator('[data-task-id="t-2"]')).to_have_attribute(
        "aria-current", "true"
    )
    expect(
        tasks.locator('[data-task-id="t-2"] .task-entry-status')
    ).to_have_attribute("data-status", "blocked")
    expect(
        sessions.locator('[data-session-id="s-2"] .session-entry-meta')
    ).to_have_class("session-entry-meta session-entry-terminated")
    expect(
        sessions.locator('[data-session-id="s-1"] .executor-band-mark')
    ).to_have_text("S")

    # Synchronous keyed React renders must be mutation-free for equal snapshots.
    focused_task = tasks.locator('[data-task-id="t-2"]')
    focused_session = sessions.locator('[data-session-id="s-1"]')
    tasks.evaluate(
        "el => {el.style.height='45px';el.style.overflowY='scroll';el.scrollTop=35;}"
    )
    focused_task.focus()
    expect(focused_task).to_be_focused()
    scroll_before = tasks.evaluate("el => el.scrollTop")
    page.evaluate("""() => {
      window.__syntheticFocusedTask=document.activeElement;
      window.__syntheticTaskChanges=0;
      window.__syntheticSessionChanges=0;
      for (const [id, counter] of [
        ['react-tasks-contract','__syntheticTaskChanges'],
        ['react-sessions-contract','__syntheticSessionChanges']
      ]) {
        new MutationObserver(records=>{
          for(const r of records) window[counter]+=r.type==='attributes'?1:r.addedNodes.length+r.removedNodes.length;
        }).observe(document.getElementById(id),{subtree:true,attributes:true,childList:true});
      }
      window.__taskView.renderTasks({ ...window.__taskModel, tasks:window.__taskModel.tasks.map(t=>({...t})) });
      window.__taskView.renderSessions({ ...window.__sessionModel, sessions:window.__sessionModel.sessions.map(s=>({...s})) });
    }""")
    assert page.evaluate("window.__syntheticTaskChanges") == 0
    assert page.evaluate("window.__syntheticSessionChanges") == 0
    expect(focused_task).to_be_focused()
    assert focused_task.evaluate("el => el === window.__syntheticFocusedTask")
    assert tasks.evaluate("el => el.scrollTop") == scroll_before

    # Executor rename/offline changes metadata on existing keyed DOM rows.
    page.evaluate("""() => {
      window.__syntheticSession = document.querySelector('#react-sessions-contract [data-session-id="s-1"]');
      window.__taskView.renderSessions({...window.__sessionModel, sessions:[
        {...window.__sessionModel.sessions[0],executor:'HP',meta:'executor offline (today)',tooltip:'Attached — HP'},
        window.__sessionModel.sessions[1]
      ]});
    }""")
    assert focused_session.evaluate("el => el === window.__syntheticSession")
    expect(focused_session.locator(".executor-band-mark")).to_have_text("H")
    expect(focused_session.locator(".session-entry-meta")).to_contain_text(
        "offline"
    )
    focused_session.click()
    tasks.locator('[data-session-id="u-1"]').click()
    tasks.locator('[data-task-id="t-1"]').click()
    assert page.evaluate("window.__taskClicks") == {
        "task": ["t-1"],
        "unattached": ["u-1"],
        "session": ["s-1"],
    }

    page.evaluate("""() => {
      window.__taskView.renderTasks({ ...window.__taskModel,
        tasks:window.__taskModel.tasks.filter(t=>t.id!=='t-2'),
        unattached:[], selectedTaskId:'t-1' });
      window.__taskView.renderSessions({sessions:[],selectedSessionId:'',emptyMessage:'No retained sessions'});
    }""")
    expect(tasks.locator('[data-task-id="t-1"]')).to_have_attribute(
        "aria-current", "true"
    )
    expect(tasks.locator('[data-task-id="t-2"]')).to_have_count(0)
    expect(sessions.locator(".empty-state")).to_have_text(
        "No retained sessions"
    )
    page.evaluate("""() => window.__taskView.renderTasks({
      tasks:[],unattached:[],selectedTaskId:'',selectedSessionId:'',emptyMessage:'Access revoked'
    })""")
    expect(tasks.locator(".task-entry")).to_have_count(0)
    expect(tasks.locator(".empty-state")).to_have_text("Access revoked")
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate(
        "document.documentElement.scrollWidth <= window.innerWidth + 2"
    )
    harness.assert_clean_browser()


def test_react_task_progress_and_session_details(
    browser_harness: BrowserHarness,
) -> None:
    harness = browser_harness
    harness.login()
    harness.wait_executor_online()
    page = harness.page
    assert page.evaluate(
        "typeof window.WorkgateReactTaskDetails?.mount === 'function'"
    )

    # Actual authenticated controller, real Task and linked Session.
    created = harness.api(
        "POST",
        "/tools/task",
        body={"action": "create", "label": "react-detail-task"},
    )
    assert created["status"] == 200 and not created["payload"].get("isError"), (
        created
    )
    task_id = created["payload"]["structuredContent"]["result"]["task_id"]
    session = harness.api(
        "POST",
        "/tools/session_start",
        body={
            "executor_id": harness.executor_id,
            "task_id": task_id,
            "workdir": ".",
        },
    )
    assert session["status"] == 200 and not session["payload"].get("isError"), (
        session
    )
    session_id = session["payload"]["structuredContent"]["session_id"]
    page.goto(
        f"{harness.base_url}/ui?task_id={task_id}&session_id={session_id}#tasks"
    )
    expect(page.locator("#connection-state")).to_have_text("Connected")
    expect(page.locator("#task-state")).to_have_text(task_id)
    expect(page.locator("#task-status")).to_have_text("active")
    expect(page.locator("#task-status")).to_have_attribute(
        "data-status", "active"
    )
    expect(page.locator("#task-objective")).not_to_be_empty()
    expect(page.locator(".task-progress-findings")).to_be_hidden()
    page.locator("#task-tab-sessions").click()
    expect(page.locator("#session-detail-id")).to_have_text(session_id)
    expect(page.locator("#session-detail-executor-id")).to_have_text(
        harness.executor_id
    )
    expect(page.locator("#session-detail-title")).not_to_be_empty()
    expect(page.locator("#session-detail-executor-avatar")).not_to_be_empty()
    expect(page.locator("#session-detail-status")).to_contain_text("Available")
    page.locator(".task-session-metadata summary").click()
    expect(page.locator(".task-session-metadata")).to_have_attribute("open", "")
    page.locator("#tasks-refresh").click()
    expect(page.locator("#session-detail-id")).to_have_text(session_id)
    expect(page.locator(".task-session-metadata")).to_have_attribute("open", "")
    expect(page.locator('[data-task-action="finish"]')).to_be_enabled()

    # Independent view instance: identities, safe text, unchanged reconciling,
    # updated same-session metadata, Task status/arrays, and session reset.
    page.evaluate("""() => {
      const wrap = document.createElement('div');
      wrap.id='task-details-react-contract';
      wrap.innerHTML='<div class="task-progress-lead"></div><dl class="session-task-grid"></dl>' +
        '<div class="session-detail-heading"></div><details class="task-session-metadata"><summary>Session metadata</summary>'+
        '<dl class="session-detail-grid"></dl></details>';
      document.getElementById('app-main').append(wrap);
      const roots = Array.from(wrap.querySelectorAll('.task-progress-lead,.session-task-grid,.session-detail-heading,.session-detail-grid'));
      window.__taskDetailsRoots = roots;
      window.__taskDetailsView = window.WorkgateReactTaskDetails.mount(...roots);
      window.__taskDetailsModel = {
        objective:'<img src=x onerror="window.__taskDetailsXss=1">',
        status:'blocked',summary:'Summarized safely',nextAction:'Retry later',
        findings:'• First fact\\n• Second fact',blockers:'• Blocked by dependency',
        hasFindings:true,hasBlockers:true
      };
      window.__sessionDetailsModel = {
        executor:'Spark',title:'Session Label',status:'Available (today)',state:'available',
        taskCreated:'Created Task task-auto automatically',sessionId:'session-a',
        executorId:'exec-a',workdir:'/tmp/sample',created:'Today',updated:'Now'
      };
      window.__taskDetailsXss=0;
      window.__taskDetailsView.renderTask(window.__taskDetailsModel);
      window.__taskDetailsView.renderSession(window.__sessionDetailsModel);
    }""")
    wrap = page.locator("#task-details-react-contract")
    expect(wrap.locator("#task-objective")).to_contain_text("<img src=x")
    assert wrap.locator("#task-objective img").count() == 0
    assert page.evaluate("window.__taskDetailsXss") == 0
    expect(wrap.locator("#task-status")).to_have_attribute(
        "data-status", "blocked"
    )
    expect(wrap.locator(".task-progress-findings")).to_be_visible()
    expect(wrap.locator("#task-findings")).to_contain_text("Second fact")
    expect(wrap.locator("#session-detail-task-created")).to_be_visible()
    expect(wrap.locator("#session-detail-task-created")).to_have_text(
        "Created Task task-auto automatically"
    )
    expect(wrap.locator("#session-detail-executor-avatar")).to_have_text("S")
    expect(wrap.locator("#session-detail-status")).to_have_attribute(
        "data-state", "available"
    )
    details = wrap.locator(".task-session-metadata")
    details.locator("summary").click()
    expect(details).to_have_attribute("open", "")
    metadata = wrap.locator(".session-detail-grid")
    metadata.evaluate(
        "el => {el.style.maxHeight='32px';el.style.overflowY='scroll';el.scrollTop=20;}"
    )
    focus = wrap.locator("#session-detail-executor-id")
    focus.evaluate("el => {el.tabIndex=0;el.focus({preventScroll:true});}")
    expect(focus).to_be_focused()
    scroll_before = metadata.evaluate("el => el.scrollTop")
    assert scroll_before > 0

    # Identical snapshots must not mutate the DOM, including ARIA/status bits.
    page.evaluate("""() => {
      window.__taskDetailsFocus = document.activeElement;
      window.__taskDetailsDisclosure = document.querySelector('#task-details-react-contract details');
      window.__taskDetailsMutationCount=0;
      for (const root of window.__taskDetailsRoots) {
        new MutationObserver(records => {
          for (const r of records) window.__taskDetailsMutationCount +=
            r.type==='attributes'?1:r.addedNodes.length+r.removedNodes.length;
        }).observe(root,{subtree:true,attributes:true,childList:true});
      }
      window.__taskDetailsView.renderTask({...window.__taskDetailsModel});
      window.__taskDetailsView.renderSession({...window.__sessionDetailsModel});
    }""")
    assert page.evaluate("window.__taskDetailsMutationCount") == 0
    expect(focus).to_be_focused()
    assert focus.evaluate("el => el === window.__taskDetailsFocus")
    assert details.evaluate("el => el === window.__taskDetailsDisclosure")
    assert metadata.evaluate("el => el.scrollTop") == scroll_before

    page.evaluate("""() => {
      window.__taskDetailsView.renderTask({ ...window.__taskDetailsModel,
        status:'completed', findings:'—',blockers:'—',hasFindings:false,hasBlockers:false
      });
      window.__taskDetailsView.renderSession({...window.__sessionDetailsModel,
        executor:'HP',status:'Unavailable (executor offline)',state:'warning',
        taskCreated:'',updated:'Later'
      });
    }""")
    expect(wrap.locator("#task-status")).to_have_attribute(
        "data-status", "completed"
    )
    expect(wrap.locator(".task-progress-findings")).to_be_hidden()
    expect(wrap.locator(".task-progress-blockers")).to_be_hidden()
    expect(wrap.locator("#session-detail-status")).to_contain_text(
        "executor offline"
    )
    expect(wrap.locator("#session-detail-status")).to_have_attribute(
        "data-state", "warning"
    )
    expect(wrap.locator("#session-detail-task-created")).to_be_hidden()
    expect(wrap.locator("#session-detail-executor-avatar")).to_have_text("H")
    expect(wrap.locator("#session-detail-updated")).to_have_text("Later")
    expect(details).to_have_attribute("open", "")
    expect(focus).to_be_focused()
    assert metadata.evaluate("el => el.scrollTop") == scroll_before
    page.evaluate("""() => {
      window.__taskDetailsView.renderTask();
      window.__taskDetailsView.renderSession();
    }""")
    expect(wrap.locator("#session-detail-title")).to_have_text(
        "No session selected"
    )
    expect(wrap.locator("#session-detail-id")).to_have_text("—")
    expect(wrap.locator("#session-detail-status")).to_have_attribute(
        "data-state", "other"
    )
    expect(wrap.locator("#task-status")).to_have_attribute(
        "data-status", "other"
    )
    assert page.evaluate("window.__taskDetailsXss") == 0
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate(
        "document.documentElement.scrollWidth <= window.innerWidth + 2"
    )
    harness.assert_clean_browser()


def test_react_task_plan_editing(browser_harness: BrowserHarness) -> None:
    harness = browser_harness
    harness.login()
    page = harness.page
    assert page.evaluate(
        "typeof window.WorkgateReactTaskPlan?.mount === 'function'"
    )
    result = harness.api(
        "POST",
        "/tools/task",
        body={"action": "create", "label": "react-plan-edit"},
    )
    assert result["status"] == 200 and not result["payload"].get("isError"), (
        result
    )
    task_id = result["payload"]["structuredContent"]["result"]["task_id"]
    page.goto(f"{harness.base_url}/ui?task_id={task_id}#tasks")
    expect(page.locator("#connection-state")).to_have_text("Connected")
    expect(page.locator("#task-state")).to_have_text(task_id)
    page.locator("#task-tab-plan").click()
    expect(page.locator("#todo-summary span").first).to_have_text("0 total")
    expect(page.locator("#todo-list .empty-state")).to_contain_text(
        "No plan steps"
    )

    page.locator("#todo-add").click()
    rows = page.locator("#todo-list .todo-row")
    expect(rows).to_have_count(1)
    first = rows.first
    first_input = first.locator("input")
    expect(first_input).to_be_focused()
    first_input.fill("Implement cache checks")
    expect(first_input).to_have_value("Implement cache checks")
    expect(page.locator("#todo-state")).to_have_text("Unsaved changes")
    first.locator("select").first.select_option("in_progress")
    expect(first).to_have_attribute("data-status", "in_progress")
    first.locator("select").nth(1).select_option("high")
    expect(first).to_have_attribute("data-priority", "high")
    page.locator("#todo-add").click()
    expect(rows).to_have_count(2)
    second = rows.nth(1)
    second.locator("input").fill("Remove this step")
    second.get_by_role("button", name="Remove").click()
    expect(rows).to_have_count(1)
    expect(first.locator("input")).to_have_value("Implement cache checks")

    # Focus, selection and DOM identity survive a typed change in the middle.
    first_input.focus()
    first_input.press("Home")
    first_input.press("ArrowRight")
    first_input.press("x")
    expect(first_input).to_have_value("Ixmplement cache checks")
    expect(first_input).to_be_focused()

    page.locator("#todo-save").click()
    expect(page.locator("#todo-state")).to_have_text("Saved")
    persisted = harness.api("GET", f"/api/ui/todos?task_id={task_id}")
    assert persisted["status"] == 200, persisted
    persisted_todos = persisted["payload"]["data"]["todos"]
    assert len(persisted_todos) == 1, persisted_todos
    assert persisted_todos[0]["content"] == "Ixmplement cache checks"
    assert persisted_todos[0]["status"] == "in_progress"
    assert persisted_todos[0]["priority"] == "high"

    # Changing status updates counts and filtering; switching back restores
    # exactly the same keyed field, independent of its visible row index.
    first.locator("select").first.select_option("completed")
    expect(page.locator("#todo-summary span").nth(2)).to_have_text(
        "1 completed"
    )
    page.locator("#todo-filter").select_option("open")
    expect(rows).to_have_count(0)
    expect(page.locator("#todo-list .empty-state")).to_contain_text(
        "No plan steps match"
    )
    page.locator("#todo-filter").select_option("completed")
    expect(rows).to_have_count(1)
    expect(first.locator("input")).to_have_value("Ixmplement cache checks")
    expect(page.locator("#todo-save")).to_be_enabled()
    page.once("dialog", lambda dialog: dialog.dismiss())
    page.locator("#todo-refresh").click()
    expect(rows).to_have_count(1)
    expect(page.locator("#todo-state")).to_have_text("Unsaved changes")
    page.once("dialog", lambda dialog: dialog.accept())
    page.locator("#todo-refresh").click()
    expect(page.locator("#todo-state")).not_to_have_text("Unsaved changes")
    page.locator("#todo-filter").select_option("all")
    expect(first.locator("select").first).to_have_value("in_progress")
    expect(page.locator("#todo-summary span").nth(1)).to_have_text("1 open")

    # Isolated client view proves no redundant DOM writes, stable row IDs,
    # proper option fallback and safe text regardless of API content.
    page.evaluate("""() => {
      const summary=document.createElement('div');summary.id='plan-react-summary';
      const list=document.createElement('div');list.id='plan-react-list';
      document.getElementById('app-main').append(summary,list);
      window.__planActions=[];
      window.__planView=window.WorkgateReactTaskPlan.mount(summary,list,{
        content:(id,value)=>window.__planActions.push(['content',id,value]),
        status:(id,value)=>window.__planActions.push(['status',id,value]),
        priority:(id,value)=>window.__planActions.push(['priority',id,value]),
        remove:id=>window.__planActions.push(['remove',id]),
      });
      window.__planModel={
        rows:[
          {id:'step-1',index:0,content:'<img src=x onerror="window.__planXss=1">',status:'in_progress',priority:'medium'},
          {id:'step-2',index:1,content:'Write summary',status:'unexpected_status',priority:'urgent'}
        ],counts:{total:2,open:2,completed:0,skipped:0},emptyMessage:'No steps',contentMaxLength:800,
      };
      window.__planXss=0;
      window.__planView.render(window.__planModel);
    }""")
    synthetic = page.locator("#plan-react-list")
    expect(synthetic.locator(".todo-row")).to_have_count(2)
    expect(
        synthetic.locator('[data-todo-id="step-2"] select').first
    ).to_have_value("unexpected_status")
    expect(
        synthetic.locator('[data-todo-id="step-2"] select').nth(1)
    ).to_have_value("urgent")
    expect(synthetic.locator('[data-todo-id="step-1"] input')).to_have_value(
        '<img src=x onerror="window.__planXss=1">'
    )
    assert synthetic.locator("img").count() == 0
    assert page.evaluate("window.__planXss") == 0
    synthetic.evaluate(
        "el=>{el.style.height='44px';el.style.overflowY='scroll';el.scrollTop=18;}"
    )
    synthetic_input = synthetic.locator('[data-todo-id="step-2"] input')
    synthetic_input.focus()
    expect(synthetic_input).to_be_focused()
    scroll_before = synthetic.evaluate("el=>el.scrollTop")
    assert scroll_before > 0
    page.evaluate("""() => {
      window.__planFocused=document.activeElement;
      window.__planChanges=0;
      for(const id of ['plan-react-summary','plan-react-list']) {
        new MutationObserver(records=>{
          for(const r of records) window.__planChanges +=
            r.type==='attributes'?1:r.addedNodes.length+r.removedNodes.length;
        }).observe(document.getElementById(id),{subtree:true,attributes:true,childList:true});
      }
      window.__planView.render({...window.__planModel,
        rows:window.__planModel.rows.map(item=>({...item}))});
    }""")
    assert page.evaluate("window.__planChanges") == 0
    assert synthetic_input.evaluate("el=>el===window.__planFocused")
    assert synthetic.evaluate("el=>el.scrollTop") == scroll_before
    page.evaluate("""() => window.__planView.render({...window.__planModel,
      rows:[window.__planModel.rows[1],window.__planModel.rows[0]]})""")
    assert synthetic_input.evaluate("el=>el===window.__planFocused")
    page.evaluate("""() => window.__planView.render({...window.__planModel,
      rows:[],emptyMessage:'Access revoked'})""")
    expect(synthetic.locator(".empty-state")).to_have_text("Access revoked")
    expect(synthetic.locator(".todo-row")).to_have_count(0)
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate(
        "document.documentElement.scrollWidth <= window.innerWidth + 2"
    )
    harness.assert_clean_browser()


def test_react_session_integration_grouped_lists(
    browser_harness: BrowserHarness,
) -> None:
    harness = browser_harness
    harness.login()
    page = harness.page
    assert page.evaluate(
        "typeof window.WorkgateReactSessionIntegrations?.mount === 'function'"
    )

    # The same viewer independently mounts MCPs and effective Skills. Keep the
    # test independent of the host Executor's installed Skills/plugins.
    page.evaluate("""() => {
      const mcp = document.createElement('div');
      mcp.id = 'react-mcp-contract'; mcp.className = 'session-integrations-list';
      const skills = document.createElement('div');
      skills.id = 'react-skills-contract'; skills.className = 'session-integrations-list';
      document.getElementById('app-main').append(mcp, skills);
      window.__integrationViews = window.WorkgateReactSessionIntegrations.mount(mcp, skills);
      window.__integrationMcp = [
        {heading:'Executor', entries:[
          {name:'shared',state:'Enabled'}, {name:'local-mcp',state:'Disabled'}]},
        {heading:'Control',entries:[
          {name:'shared',state:'Overridden'}, {name:'control-mcp',state:'Enabled'}]},
      ];
      window.__integrationSkills = [
        {heading:'Project',entries:[{name:'<img src=x onerror="window.__integrationXss=1">',state:'Effective'}]},
        {heading:'Executor',entries:[{name:'user-skill',state:'Effective'}]},
        {heading:'Executor (User Global)',entries:[{name:'global-skill',state:'Effective'}]},
        {heading:'Control',entries:[{name:'control-skill',state:'Effective'}]},
      ];
      window.__integrationXss=0;
      window.__integrationViews.render('mcp',window.__integrationMcp);
      window.__integrationViews.render('skills',window.__integrationSkills);
    }""")
    mcp = page.locator("#react-mcp-contract")
    skills = page.locator("#react-skills-contract")
    expect(mcp.locator(".executor-manage-group h4")).to_have_text(
        ["Executor", "Control"]
    )
    expect(skills.locator(".executor-manage-group h4")).to_have_text(
        ["Project", "Executor", "Executor (User Global)", "Control"]
    )
    expect(mcp.locator(".executor-manage-row")).to_have_count(4)
    expect(
        mcp.locator(".executor-manage-row").filter(has_text="shared")
    ).to_have_count(2)
    expect(mcp.locator(".executor-manage-pill")).to_have_text(
        ["Enabled", "Disabled", "Overridden", "Enabled"]
    )
    assert mcp.locator(".executor-manage-pill").evaluate_all(
        "items => items.map(item=>item.dataset.enabled)"
    ) == ["true", "false", "false", "true"]
    expect(skills).to_contain_text(
        '<img src=x onerror="window.__integrationXss=1">'
    )
    assert skills.locator("img").count() == 0
    assert page.evaluate("window.__integrationXss") == 0
    assert mcp.locator("button, input, select").count() == 0

    # Equal new object snapshots must preserve actual DOM, focus and scroll.
    mcp.evaluate(
        "el=>{el.style.display='block';el.style.height='35px';el.style.minHeight='0';el.style.overflowY='scroll';el.scrollTop=18;}"
    )
    retained = mcp.locator(".executor-manage-row").first
    retained.evaluate("el=>{el.tabIndex=0;el.focus({preventScroll:true});}")
    expect(retained).to_be_focused()
    scroll_before = mcp.evaluate("el=>el.scrollTop")
    assert scroll_before > 0, mcp.evaluate(
        "el=>({height:el.clientHeight,scrollHeight:el.scrollHeight,overflow:getComputedStyle(el).overflowY})"
    )
    page.evaluate("""() => {
      window.__retainedIntegrationRow=document.activeElement;
      window.__integrationChanges=0;
      for(const id of ['react-mcp-contract','react-skills-contract']) {
        new MutationObserver(records=>{
          for(const r of records) window.__integrationChanges+=
            r.type==='attributes'?1:r.addedNodes.length+r.removedNodes.length;
        }).observe(document.getElementById(id),{subtree:true,attributes:true,childList:true});
      }
      window.__integrationViews.render('mcp',window.__integrationMcp.map(group=>({
        heading:group.heading,entries:group.entries.map(entry=>({...entry}))
      })));
      window.__integrationViews.render('skills',window.__integrationSkills.map(group=>({
        heading:group.heading,entries:group.entries.map(entry=>({...entry}))
      })));
    }""")
    assert page.evaluate("window.__integrationChanges") == 0
    expect(retained).to_be_focused()
    assert retained.evaluate("el=>el === window.__retainedIntegrationRow")
    assert mcp.evaluate("el=>el.scrollTop") == scroll_before

    # Updated enabled state and simultaneous scope isolation retain keyed rows.
    page.evaluate("""() => window.__integrationViews.render('mcp',[
      {...window.__integrationMcp[0],entries:[
        {...window.__integrationMcp[0].entries[0],state:'Disabled'},
        window.__integrationMcp[0].entries[1]
      ]},window.__integrationMcp[1]])""")
    expect(mcp.locator(".executor-manage-pill").first).to_have_text("Disabled")
    expect(mcp.locator(".executor-manage-pill").first).to_have_attribute(
        "data-enabled", "false"
    )
    assert retained.evaluate("el=>el === window.__retainedIntegrationRow")
    expect(skills.locator(".executor-manage-row")).to_have_count(4)

    page.evaluate("() => window.__integrationViews.render('skills',[])")
    expect(skills.locator(".executor-manage-row")).to_have_count(0)
    expect(mcp.locator(".executor-manage-row")).to_have_count(4)
    page.evaluate("() => window.__integrationViews.render('mcp',[])")
    expect(mcp.locator(".executor-manage-row")).to_have_count(0)
    assert page.evaluate("window.__integrationXss") == 0
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate(
        "document.documentElement.scrollWidth <= window.innerWidth + 2"
    )
    harness.assert_clean_browser()


def test_react_terminal_rail_and_executor_locations(
    browser_harness: BrowserHarness,
) -> None:
    harness = browser_harness
    harness.login()
    harness.wait_executor_online()
    page = harness.page
    assert page.evaluate(
        "typeof window.WorkgateReactTerminalRail?.mount === 'function'"
    )
    harness.navigate("terminals")
    executor_id = harness.executor_id
    real_location = page.locator(
        f'#terminal-executor-locations [data-executor-id="{executor_id}"]'
    )
    expect(real_location).to_be_visible()
    expect(real_location).to_have_attribute("aria-current", "true")
    expect(real_location).to_be_enabled()
    shell_id = _start_terminal(harness, "react-rail-shell")
    real_shell = page.locator("#terminal-list .terminal-session").filter(
        has_text="react-rail-shell"
    )
    expect(real_shell).to_have_count(1)
    expect(real_shell).to_have_attribute("aria-current", "true")
    expect(real_shell.locator(".terminal-session-icon")).to_be_visible()
    expect(page.locator("#terminal-count")).to_contain_text("1")
    real_shell.click()
    expect(real_shell).to_have_attribute("aria-current", "true")
    expect(page.locator("#terminal-executor")).to_have_value(executor_id)
    page.locator("#terminal-search").fill("no-such-terminal")
    expect(page.locator("#terminal-list .empty-state")).to_have_text(
        "No matching sessions."
    )
    page.locator("#terminal-search").fill("")
    expect(real_shell).to_be_visible()
    expect(real_shell).to_have_attribute("aria-current", "true")
    page.locator("#terminal-kill").click()
    expect(
        page.locator("#terminal-list .terminal-session").filter(
            has_text=shell_id
        )
    ).to_have_count(0)

    # Independent mounts can test error/unavailable and cross-Executor ID
    # collisions without modifying the real Executor fleet or PTY transport.
    page.evaluate("""() => {
      const locations = document.createElement('nav');locations.id='react-terminal-locations-contract';
      locations.className='terminal-executor-locations';
      const shells = document.createElement('nav');shells.id='react-terminal-shells-contract';
      shells.className='terminal-list';
      document.getElementById('app-main').append(locations,shells);
      window.__terminalRailClicks = {executor:[],shell:[]};
      window.__terminalRailView=window.WorkgateReactTerminalRail.mount(locations,shells,{
        executor:id=>window.__terminalRailClicks.executor.push(id),
        shell:id=>window.__terminalRailClicks.shell.push(id),
      });
      window.__terminalLocations=[
        {id:'ex-1',name:'Alpha',state:'online'},
        {id:'ex-2',name:'<img src=x onerror="window.__terminalXss=1">',state:'online'},
        {id:'ex-3',name:'Offline',state:'offline'},
      ];
      window.__terminalShells={executorId:'ex-1',selectedShellId:'shell-b',emptyMessage:'No sessions',entries:[
        {id:'shell-a',name:'Shell A',title:'ex-1, shell-a, /tmp'},
        {id:'shell-b',name:'Shell B',title:'ex-1, shell-b, /home'},
        {id:'shell-c',name:'Shell C',title:'ex-1, shell-c, /data'}
      ]};
      window.__terminalXss=0;
      window.__terminalRailView.renderExecutors(window.__terminalLocations,'ex-1');
      window.__terminalRailView.renderSessions(window.__terminalShells);
    }""")
    locations = page.locator("#react-terminal-locations-contract")
    shells = page.locator("#react-terminal-shells-contract")
    expect(locations.locator("button")).to_have_count(3)
    expect(locations.locator('[data-executor-id="ex-3"]')).to_be_disabled()
    expect(
        locations.locator('[data-executor-id="ex-3"] .terminal-location-dot')
    ).not_to_have_class("terminal-location-dot online")
    expect(locations.locator('[data-executor-id="ex-1"]')).to_have_attribute(
        "aria-current", "true"
    )
    expect(shells.locator(".terminal-session")).to_have_count(3)
    expect(shells.locator(".terminal-session").nth(1)).to_have_attribute(
        "aria-current", "true"
    )
    expect(shells.locator(".terminal-session-icon")).to_have_count(3)
    assert locations.locator("img").count() == 0
    assert page.evaluate("window.__terminalXss") == 0
    locations.locator('[data-executor-id="ex-3"]').click(force=True)
    assert page.evaluate("window.__terminalRailClicks.executor") == []
    locations.locator('[data-executor-id="ex-2"]').click()
    shells.locator(".terminal-session").first.click()
    assert page.evaluate("window.__terminalRailClicks") == {
        "executor": ["ex-2"],
        "shell": ["shell-a"],
    }

    # Identical cloned snapshots must not mutate DOM, replace keyed buttons,
    # remove keyboard focus, or reset the actual rail scroll positions.
    shells.evaluate(
        "el => {el.style.display='block';el.style.height='40px';el.style.minHeight='0';el.style.overflowY='scroll';el.scrollTop=22;}"
    )
    selected = shells.locator(".terminal-session").nth(1)
    selected.focus()
    expect(selected).to_be_focused()
    scroll_before = shells.evaluate("el => el.scrollTop")
    assert scroll_before > 0
    page.evaluate("""() => {
      window.__savedShell=document.activeElement;
      window.__savedExecutor=document.querySelector('#react-terminal-locations-contract [data-executor-id="ex-2"]');
      window.__terminalRailChanges=0;
      for(const id of ['react-terminal-locations-contract','react-terminal-shells-contract']){
        new MutationObserver(records=>{
          for(const r of records) window.__terminalRailChanges+=
            r.type==='attributes'?1:r.addedNodes.length+r.removedNodes.length;
        }).observe(document.getElementById(id),{subtree:true,attributes:true,childList:true});
      }
      window.__terminalRailView.renderExecutors(window.__terminalLocations.map(row=>({...row})),'ex-1');
      window.__terminalRailView.renderSessions({...window.__terminalShells,
        entries:window.__terminalShells.entries.map(row=>({...row}))});
    }""")
    assert page.evaluate("window.__terminalRailChanges") == 0
    expect(selected).to_be_focused()
    assert selected.evaluate("el => el === window.__savedShell")
    assert shells.evaluate("el => el.scrollTop") == scroll_before
    assert locations.locator('[data-executor-id="ex-2"]').evaluate(
        "el => el === window.__savedExecutor"
    )

    # Status and names can update in place; reordered shells retain keys.
    page.evaluate("""() => {
      window.__terminalRailView.renderExecutors([
        {...window.__terminalLocations[0],state:'offline'},
        {...window.__terminalLocations[1],name:'Renamed Beta'},
        window.__terminalLocations[2]],'ex-2');
      window.__terminalRailView.renderSessions({...window.__terminalShells,
        entries:[window.__terminalShells.entries[2],window.__terminalShells.entries[1],window.__terminalShells.entries[0]]});
    }""")
    expect(locations.locator('[data-executor-id="ex-1"]')).to_be_disabled()
    expect(locations.locator('[data-executor-id="ex-2"]')).to_have_attribute(
        "aria-current", "true"
    )
    expect(locations.locator('[data-executor-id="ex-2"]')).to_contain_text(
        "Renamed Beta"
    )
    expect(selected).to_be_focused()
    assert selected.evaluate("el => el === window.__savedShell")

    # Same shell ID in a different Executor must remount the scoped row.
    page.evaluate("""() => window.__terminalRailView.renderSessions({
      executorId:'ex-2',selectedShellId:'',emptyMessage:'Not loaded',
      entries:[{id:'shell-b',name:'New scope shell',title:'ex-2, shell-b'}]
    })""")
    expect(shells.locator(".terminal-session")).to_have_count(1)
    expect(shells.locator(".terminal-session")).to_have_text("New scope shell")
    assert not shells.locator(".terminal-session").evaluate(
        "el => el === window.__savedShell"
    )
    page.evaluate("""() => {
      window.__terminalRailView.renderSessions({executorId:'ex-2',selectedShellId:'',entries:[],emptyMessage:'Unavailable'});
      window.__terminalRailView.renderExecutors([], '');
    }""")
    expect(shells.locator(".empty-state")).to_have_text("Unavailable")
    expect(locations.locator("button")).to_have_count(0)
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate(
        "document.documentElement.scrollWidth <= window.innerWidth + 2"
    )
    harness.assert_clean_browser()
