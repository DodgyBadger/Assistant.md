/** Private, ephemeral human controls for one task-owned browser page. */
(function browserHandoffModule(window, document) {
    const EDITING_KEYS = new Set([
        'Tab', 'Enter', 'Backspace', 'Delete', 'ArrowLeft', 'ArrowRight',
        'ArrowUp', 'ArrowDown', 'Home', 'End',
    ]);
    const ACTIVE = new Set(['waiting', 'human']);
    const HUMAN_STEPS = {
        sign_in: 'Sign in in the browser viewer, then select Return control.',
        credential: 'Enter and submit the requested credential in the browser viewer, then select Return control.',
        verification: 'Complete the verification in the browser viewer, then select Return control.',
    };
    const RETURNED_NOTICE = 'Control returned to the assistant.';
    const bytes = (text) => new TextEncoder().encode(text).length;

    function create({ state, createContext, getRevisionRequest, onRevised, onRevisionError }) {
        let active = null, latest = null, recovery = null, lookup = null, ending = null, endFailure = null;
        let revision = 0;
        const sameGeneration = (a, b) => a && b && ['handoff_id', 'task_id', 'browser_id', 'page_id'].every(key => a[key] === b[key]);
        const connected = (context, sessionId) => Boolean(context && sessionId &&
            context.browserHandoffSessionId === sessionId && context.messageDiv.isConnected);
        const validView = view => view && /^[a-f0-9]{32}$/.test(view.handoff_id || '') &&
            /^task_[a-f0-9]{32}$/.test(view.task_id || '') && /^[a-f0-9]{32}$/.test(view.page_id || '') &&
            /^[a-f0-9]{32}$/.test(view.browser_id || '') &&
            ['waiting', 'human', 'stopped', 'returned', 'expired', 'closed', 'cleanup_unconfirmed'].includes(view.status);

        async function metadataRequest(sessionId, suffix, method, controller) {
            const timer = setTimeout(() => controller.abort(), method === 'POST' ? 20000 : 10000);
            try {
                const response = await fetch(`api/chat/sessions/${encodeURIComponent(sessionId)}/browser-handoff${suffix}`, {
                    method, signal: controller.signal, cache: 'no-store', credentials: 'same-origin', redirect: 'error',
                });
                if (!response.ok) throw { status: response.status };
                const view = await response.json();
                if (!validView(view)) throw { reason: 'invalid_handoff' };
                return view;
            } finally { clearTimeout(timer); }
        }

        async function restore(sessionId = state.sessionId, isCurrent = () => state.sessionId === sessionId) {
            if (!sessionId || sessionId !== state.sessionId || !isCurrent() || ending?.sessionId === sessionId) return;
            const version = ++revision;
            lookup?.abort();
            const controller = new AbortController();
            lookup = controller;
            try {
                const view = await metadataRequest(sessionId, '', 'GET', controller);
                if (version !== revision || state.sessionId !== sessionId || !isCurrent()) return;
                let context = connected(latest, sessionId) && sameGeneration(latest.browserHandoff, view) ? latest : null;
                if (!context && !ACTIVE.has(view.status) && view.status !== 'stopped') return;
                if (!context) {
                    recovery?.messageDiv.remove();
                    context = createContext();
                    context.browserRecovery = true;
                    recovery = context;
                }
                render(context, { browser_handoff: view }, true);
                if (endFailure?.sessionId === sessionId) {
                    if (sameGeneration(endFailure.view, view)) {
                        context.browserHandoffNotice.textContent = 'The previous end request did not complete. This browser session is still available.';
                    }
                    endFailure = null;
                }
            } catch (error) {
                if (version !== revision || state.sessionId !== sessionId || !isCurrent()) return;
                if (endFailure?.sessionId === sessionId && !connected(latest, sessionId)) {
                    recovery?.messageDiv.remove();
                    const context = createContext();
                    context.browserRecovery = true;
                    recovery = context;
                    render(context, { browser_handoff: endFailure.view });
                }
                if (connected(latest, sessionId)) {
                    if (error.status === 404) {
                        if (active?.sessionId === sessionId) close(active);
                        latest.browserHandoffUnavailableFor = latest.browserHandoff.handoff_id;
                        latest.browserHandoffButton.disabled = true;
                        latest.browserHandoffButton.textContent = 'Browser session ended';
                        if (latest.browserHandoff.status !== 'returned') latest.browserHandoffNotice.textContent = '';
                    } else if (!ending && latest.browserHandoffButton.disabled) {
                        latest.browserHandoffNotice.setAttribute('role', 'alert');
                        latest.browserHandoffNotice.textContent = 'Browser state could not be refreshed. Reload the chat to check its state.';
                    }
                    if (endFailure?.sessionId === sessionId) {
                        latest.browserHandoffButton.disabled = true;
                        latest.browserHandoffNotice.setAttribute('role', 'alert');
                        latest.browserHandoffNotice.textContent = 'Browser termination could not be confirmed. Check the session state before continuing.';
                    }
                }
            } finally { if (lookup === controller) lookup = null; }
        }

        async function endSession(context) {
            const sessionId = context.browserHandoffSessionId, view = context.browserHandoff;
            if (ending || !connected(context, state.sessionId) || (!ACTIVE.has(view?.status) && view?.status !== 'stopped')) return;
            ++revision;
            lookup?.abort();
            lookup = null;
            ending = { sessionId, view };
            context.browserEnding = true;
            context.browserHandoffButton.disabled = true;
            context.browserHandoffNotice.textContent = 'Ending browser session…';
            if (active?.sessionId === sessionId) close(active);
            let reconcile = false;
            try {
                const closed = await metadataRequest(sessionId, `/${encodeURIComponent(view.handoff_id)}/close`, 'POST', new AbortController());
                if (!sameGeneration(view, closed) || closed.status !== 'closed') throw { reason: 'invalid_handoff' };
                if (endFailure?.sessionId === sessionId) endFailure = null;
                if (connected(context, state.sessionId) && sameGeneration(context.browserHandoff, view)) {
                    render(context, { browser_handoff: closed });
                }
            } catch (error) {
                reconcile = true;
                if (error.status !== 404 && error.status !== 409) endFailure = { sessionId, view };
                if (connected(context, state.sessionId) && sameGeneration(context.browserHandoff, view)) {
                    context.browserHandoffNotice.setAttribute('role', 'alert');
                    context.browserHandoffNotice.textContent = 'Browser termination could not be confirmed. Reload the chat to check its state.';
                }
            } finally {
                context.browserEnding = false;
                ending = null;
                // History may have replaced the original message while End was
                // in flight. Reconcile the displayed session, never retry End.
                const displayedSession = state.sessionId;
                if (displayedSession && (displayedSession !== sessionId || reconcile || !connected(context, sessionId))) void restore(displayedSession);
            }
        }

        function current(run) {
            return active === run && run.dialog.open && run.context.messageDiv.isConnected &&
                state.sessionId === run.sessionId &&
                run.context.browserHandoff?.handoff_id === run.view.handoff_id &&
                run.context.browserHandoff?.task_id === run.view.task_id &&
                run.context.browserHandoff?.page_id === run.view.page_id &&
                run.context.messageDiv.getClientRects().length > 0 &&
                ACTIVE.has(run.context.browserHandoff?.status);
        }

        function visible(run, epoch) {
            return current(run) && run.epoch === epoch && !document.hidden;
        }

        function clearPixels(run) {
            run.metadata = null;
            run.hasFrame = false;
            run.image.hidden = true;
            run.image.removeAttribute('src');
            for (const url of run.urls) URL.revokeObjectURL(url);
            run.urls.clear();
        }

        function discardInput(run) {
            run.queue.length = 0;
            run.selection = null;
            run.keyboard.value = '';
            run.composing = false;
        }

        function controls(run) {
            run.handback.disabled = run.returning || run.queue.length > 0 || !run.claimed || !run.hasFrame ||
                (run.withInstructions && !run.instructions.value.trim());
            run.more.disabled = run.returning || run.queue.length > 0 || !run.claimed || !run.hasFrame;
            run.instructions.readOnly = run.returning || run.revisionPending;
            run.cancelInstructions.disabled = run.returning || run.revisionPending;
            run.end.disabled = run.returning || run.revisionPending;
            run.keyboard.readOnly = !run.claimed || !run.hasFrame || run.returning;
            run.image.setAttribute('aria-disabled', String(run.returning || !run.metadata));
            const windowBusy = run.returning || run.busy || run.queue.length > 0 || !run.metadata;
            run.original.disabled = windowBusy || run.framePageId === run.view.page_id;
            run.signIn.disabled = windowBusy || !run.popupId || run.framePageId === run.popupId;
            run.original.setAttribute('aria-pressed', String(run.framePageId === run.view.page_id));
            run.signIn.setAttribute('aria-pressed', String(Boolean(run.popupId) && run.framePageId === run.popupId));
        }

        function close(run = active) {
            if (!run || active !== run) return;
            active = null;
            run.returning = false;
            run.epoch += 1;
            clearTimeout(run.timer);
            run.request?.abort();
            discardInput(run);
            clearPixels(run);
            run.observer?.disconnect();
            run.listeners.abort();
            run.dialog.close();
            run.dialog.remove();
            if (run.opener.isConnected) run.opener.focus();
        }

        async function request(run, suffix, init = {}) {
            const controller = new AbortController();
            run.request = controller;
            const deadline = setTimeout(() => controller.abort(), 10000);
            try {
                const response = await fetch(run.path + suffix, {
                    ...init, signal: controller.signal, cache: 'no-store',
                    credentials: 'same-origin', redirect: 'error',
                });
                if (!response.ok) {
                    const data = await response.json().catch(() => ({}));
                    throw { reason: data.detail, status: response.status, retire: data.requires_fresh_session === true };
                }
                // Keep the deadline and request owner through body consumption.
                return suffix === '/frame'
                    ? { headers: response.headers, blob: await response.blob() }
                    : await response.json();
            } finally {
                clearTimeout(deadline);
                if (run.request === controller) run.request = null;
            }
        }

        async function frame(run, epoch) {
            const result = await request(run, '/frame');
            if (!visible(run, epoch)) return false;
            const { headers, blob } = result;
            const origin = headers.get('X-Browser-Origin');
            let site;
            try { site = new URL(origin); } catch { throw { reason: 'invalid_frame', retire: true }; }
            if (!['http:', 'https:'].includes(site.protocol) || site.origin !== origin || origin.length > 512) {
                throw { reason: 'invalid_frame', retire: true };
            }
            const width = Number(headers.get('X-Browser-Width'));
            const height = Number(headers.get('X-Browser-Height'));
            const counter = Number(headers.get('X-Browser-Frame'));
            const sequence = Number(headers.get('X-Browser-Sequence'));
            const popupId = headers.get('X-Browser-Popup') || '';
            const windowKind = headers.get('X-Browser-Window');
            const selectionRevision = Number(headers.get('X-Browser-Selection'));
            const metadata = {
                page_id: headers.get('X-Browser-Page'),
                view_ref: headers.get('X-Browser-View'),
                input_ref: headers.get('X-Browser-Input'),
                sequence: sequence + 1,
            };
            if (blob.type !== 'image/jpeg' || blob.size > 2000000 ||
                !Number.isInteger(width) || width < 1 || width > 1600 ||
                !Number.isInteger(height) || height < 1 || height > 1200 ||
                !Number.isSafeInteger(counter) || counter <= (metadata.page_id === run.framePageId ? run.counter : 0) ||
                !Number.isSafeInteger(sequence) || sequence < 0 ||
                headers.get('X-Browser-Root') !== run.view.page_id ||
                (popupId && !/^[a-f0-9]{32}$/.test(popupId)) ||
                !Number.isSafeInteger(selectionRevision) || selectionRevision < run.selectionRevision ||
                !((windowKind === 'original' && metadata.page_id === run.view.page_id) ||
                  (windowKind === 'sign_in' && popupId && metadata.page_id === popupId)) ||
                !/^[a-f0-9]{32}$/.test(metadata.view_ref || '') ||
                !/^[a-f0-9]{32}$/.test(metadata.input_ref || '')) {
                throw { reason: 'invalid_frame', retire: true };
            }
            run.metadata = null;
            const url = URL.createObjectURL(blob);
            run.urls.add(url);
            const decoded = new Image();
            decoded.src = url;
            await decoded.decode();
            if (!visible(run, epoch)) return false;
            // Conceal replacement pixels without collapsing their layout box:
            // display:none would clamp the modal's scroll on every refresh.
            run.image.style.visibility = 'hidden';
            run.image.src = url;
            await run.image.decode();
            if (!visible(run, epoch)) return false;
            if (run.image.naturalWidth !== width || run.image.naturalHeight !== height) {
                throw { reason: 'invalid_frame', retire: true };
            }
            for (const previous of run.urls) {
                if (previous !== url) { URL.revokeObjectURL(previous); run.urls.delete(previous); }
            }
            if (run.framePageId && (run.framePageId !== metadata.page_id || run.selectionRevision !== selectionRevision)) {
                discardInput(run);
                run.notice = windowKind === 'sign_in'
                    ? 'Sign-in window selected. Check the destination before continuing.'
                    : 'Original page selected. Inspect it before continuing.';
            }
            const popupNotice = headers.get('X-Browser-Popup-Notice');
            if (popupNotice === 'unsupported_navigation') run.notice = 'This sign-in window could not be opened. Try another sign-in method.';
            if (popupNotice === 'popup_limit') run.notice = 'Only one sign-in window can be open at a time.';
            if (popupNotice === 'navigation_timeout') run.notice = 'The sign-in window took too long to load and closed. You can try opening it again.';
            run.popupId = popupId;
            run.framePageId = metadata.page_id;
            run.selectionRevision = selectionRevision;
            run.windowControls.hidden = !popupId;
            run.windowLabel.textContent = windowKind === 'sign_in' ? 'Sign-in window' : 'Original page';
            if (run.origin && run.origin !== origin) {
                discardInput(run);
                run.notice = 'The website changed. Check the destination before continuing.';
            }
            run.origin = origin;
            run.originLabel.textContent = origin;
            run.width = width;
            run.height = height;
            run.counter = counter;
            run.metadata = metadata;
            run.hasFrame = true;
            run.image.hidden = false;
            run.image.style.visibility = '';
            return true;
        }

        function unavailable(run, error) {
            // Never display response bodies, URLs, SDK errors or private input.
            const status = Number.isInteger(error?.status) && error.status >= 400 && error.status <= 599
                ? `HTTP ${error.status}`
                : error?.reason === 'invalid_frame' ? 'invalid preview'
                    : error?.reason === 'stale_handoff' ? 'handoff changed' : 'connection or preview failure';
            run.context.browserHandoffNotice.textContent = `Browser unavailable (${run.claimed ? 'preview' : 'claim'}: ${status}). Reopen to check its state.`;
            close(run);
        }

        async function pump(run) {
            if (!current(run)) { close(run); return; }
            if (document.hidden || run.busy) return;
            if (run.returning) { void completeHandback(run); return; }
            clearTimeout(run.timer);
            const epoch = run.epoch;
            run.busy = true;
            controls(run);
            try {
                if (!run.claimed) {
                    const view = await request(run, '/claim', { method: 'POST' });
                    if (!visible(run, epoch)) return;
                    if (view.handoff_id !== run.view.handoff_id || view.task_id !== run.view.task_id ||
                        view.page_id !== run.view.page_id || view.status !== 'human') {
                        throw { reason: 'stale_handoff', retire: true };
                    }
                    run.claimed = true;
                }
                if (run.selection) {
                    const target = run.selection;
                    run.selection = null;
                    const selected = await request(run, '/page/' + encodeURIComponent(target), { method: 'POST' });
                    if (!visible(run, epoch)) return;
                    if (selected.page_id !== target || !Number.isSafeInteger(selected.selection_revision) ||
                        selected.selection_revision < run.selectionRevision) throw { reason: 'stale_input' };
                    run.selectionRevision = selected.selection_revision;
                }
                if (!await frame(run, epoch)) return;
                while (visible(run, epoch) && !run.returning && run.queue.length) {
                    const command = run.queue.shift();
                    const metadata = command.metadata || run.metadata;
                    if (!metadata) break;
                    // Coordinate intent carries the displayed frame at enqueue.
                    // Never silently retarget it after a later image/input.
                    if (command.metadata && (metadata.input_ref !== run.metadata?.input_ref ||
                        metadata.view_ref !== run.metadata?.view_ref)) {
                        discardInput(run);
                        run.notice = 'The page changed. Check it before trying again.';
                        break;
                    }
                    const { metadata: _reference, ...values } = command;
                    run.metadata = null;
                    controls(run);
                    try {
                        await request(run, '/input', {
                            method: 'POST', headers: { 'Content-Type': 'application/json' },
                            body: JSON.stringify({ ...metadata, ...values }),
                        });
                    } catch (error) {
                        // Even a failed response may follow a real native effect.
                        // Clear dependent commands and never replay this input.
                        discardInput(run);
                        run.notice = 'Input was not confirmed. Inspect the page before continuing.';
                        throw error;
                    }
                    if (!visible(run, epoch)) return;
                    if (!await frame(run, epoch)) return;
                }
                if (visible(run, epoch) && !run.returning) run.status.textContent = run.notice || 'Complete human step then return control.';
            } catch (error) {
                if (!visible(run, epoch)) return;
                discardInput(run);
                run.metadata = null;
                if (error.retire || !['browser_busy', 'frame_unavailable', 'stale_input', 'input_uncertain'].includes(error.reason)) {
                    unavailable(run, error);
                    return;
                }
                run.status.textContent = run.notice || 'Waiting for the browser. No input will be retried.';
            } finally {
                run.busy = false;
                if (!current(run)) close(run);
                else {
                    controls(run);
                    if (!document.hidden && run.returning) void completeHandback(run);
                    else if (!document.hidden) run.timer = setTimeout(() => pump(run), 600);
                }
            }
        }

        function enqueue(run, command) {
            if (!current(run) || document.hidden || !run.claimed || !run.hasFrame || run.returning) return;
            if (command.kind === 'text') {
                if (!command.text) return;
                if (bytes(command.text) > 4096) {
                    run.status.textContent = 'Enter at most 4096 bytes at a time.';
                    return;
                }
                const last = run.queue[run.queue.length - 1];
                if (last?.kind === 'text' && bytes(last.text + command.text) <= 4096) {
                    last.text += command.text;
                    controls(run);
                    return;
                }
            }
            if (run.queue.length >= 16) {
                discardInput(run);
                run.status.textContent = 'Input was too fast. Inspect the page before continuing.';
                return;
            }
            run.notice = '';
            run.queue.push(command);
            controls(run);
            if (!run.busy) void pump(run);
        }

        function handback(run) {
            if (!current(run) || document.hidden || run.returning || run.revisionPending || run.queue.length || !run.claimed || !run.hasFrame) return;
            clearTimeout(run.timer);
            // One explicit intent waits behind already-owned browser I/O.
            // Editing stops immediately; the backend still decides handback.
            if (run.withInstructions && !run.instructions.value.trim()) return;
            run.returning = true;
            discardInput(run);
            run.status.textContent = 'Returning control after the current browser update…';
            controls(run);
            if (!run.busy) void completeHandback(run);
        }

        async function completeHandback(run) {
            if (!current(run) || document.hidden || !run.returning || run.busy) return;
            const epoch = run.epoch;
            run.busy = true;
            controls(run);
            try {
                if (run.withInstructions) {
                    const prompt = run.instructions.value.trim();
                    const payload = getRevisionRequest(prompt, run.sessionId);
                    run.revisionPending = true;
                    // Cancellation of the original chat disposes its viewer.
                    // This accepted mutation owns its own transport deadline.
                    const controller = new AbortController();
                    const deadline = setTimeout(() => controller.abort(), 20000);
                    let started;
                    try {
                        const response = await fetch(`${run.path}/return-with-instructions`, {
                            method: 'POST', signal: controller.signal,
                            headers: { 'Content-Type': 'application/json' },
                            body: JSON.stringify(payload), cache: 'no-store',
                            credentials: 'same-origin', redirect: 'error',
                        });
                        const body = await response.json();
                        if (!response.ok) throw { reason: body.detail };
                        if (body.session_id !== run.sessionId || !body.task?.task_id) throw { reason: 'invalid_revision' };
                        started = body;
                    } finally { clearTimeout(deadline); }
                    if (active === run) close(run);
                    if (state.sessionId === run.sessionId) void onRevised(started, run.sessionId);
                } else {
                    await request(run, '/return', { method: 'POST' });
                    if (visible(run, epoch)) close(run);
                }
            } catch (error) {
                if (!visible(run, epoch)) {
                    if (run.withInstructions && state.sessionId === run.sessionId) onRevisionError('Returning with instructions could not be confirmed. Reload this chat to check whether the new request started.');
                    return;
                }
                run.notice = error.reason === 'credentials_pending'
                    ? 'Submit or clear password and verification fields before returning control.'
                    : 'Control could not be returned. Inspect the page and try again.';
                run.status.textContent = run.notice;
            } finally {
                run.busy = run.returning = run.revisionPending = false;
                if (current(run)) { controls(run); void pump(run); }
            }
        }

        function open(context, opener) {
            close();
            const view = context.browserHandoff;
            if (!ACTIVE.has(view?.status) || !state.sessionId || !context.messageDiv.isConnected) return;
            const dialog = document.createElement('dialog');
            dialog.className = 'browser-handoff-modal';
            dialog.setAttribute('aria-label', 'Browser');
            // All markup is fixed; website content is rendered only as pixels.
            dialog.innerHTML = `<header class="app-modal-header"><div class="browser-handoff-heading"><h2>Browsing: <output aria-label="Website origin" class="cell-mono">…</output></h2><p role="status">Opening browser…</p></div><div class="browser-handoff-actions"><div class="browser-handoff-return"><button type="button" class="ui-button-primary" data-return disabled>Return control</button><button type="button" class="ui-button-primary" data-more aria-label="More return options" aria-haspopup="menu" aria-expanded="false" disabled>▾</button><div class="browser-handoff-return-menu" role="menu" hidden><button type="button" role="menuitem" class="ui-button-secondary" data-revise>Return with instructions</button></div></div><button type="button" class="ui-button-secondary" data-end>End session</button><button type="button" class="ui-button-secondary" data-close>Close</button></div></header>
                <div class="browser-handoff-body"><div class="browser-handoff-instructions" data-instructions-panel hidden><label>Updated instructions<textarea aria-label="Updated instructions" maxlength="4000" rows="3" placeholder="What should the assistant do next?"></textarea></label><p class="text-xs text-txt-secondary">These instructions are sent to the assistant and saved in chat. Keep passwords and verification codes in the webpage.</p><button type="button" class="ui-button-secondary" data-cancel-instructions>Cancel changes</button></div><div data-window-controls hidden><span data-window-label></span>
                <button type="button" class="ui-button-secondary" data-original>Original page</button>
                <button type="button" class="ui-button-secondary" data-sign-in>Sign-in window</button></div>
                <div class="browser-handoff-preview" role="group" aria-label="Browser page controls" tabindex="0"><img alt="Browser page" draggable="false" hidden></div>
                <label>Keyboard input<input type="password" aria-label="Browser keyboard input" autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false" placeholder="Type or paste into the focused page field" readonly></label>
                <p class="text-xs text-txt-secondary">Click the page to focus a field, then type or paste. Tab moves within the page; Shift+Tab leaves keyboard input. Escape closes this window; you can reopen it from chat.</p>
                </div>`;
            document.body.appendChild(dialog);
            const run = {
                context, opener, view, dialog, sessionId: state.sessionId,
                path: `api/chat/sessions/${encodeURIComponent(state.sessionId)}/browser-handoff/${encodeURIComponent(view.handoff_id)}`,
                listeners: new AbortController(), request: null, urls: new Set(), queue: [],
                epoch: 0, counter: 0, metadata: null, claimed: false, hasFrame: false,
                selection: null, selectionRevision: 0, popupId: '', framePageId: '',
                windowControls: dialog.querySelector('[data-window-controls]'),
                windowLabel: dialog.querySelector('[data-window-label]'),
                original: dialog.querySelector('[data-original]'), signIn: dialog.querySelector('[data-sign-in]'),
                busy: false, returning: false, composing: false, notice: '',
                preview: dialog.querySelector('.browser-handoff-preview'),
                image: dialog.querySelector('img'), keyboard: dialog.querySelector('input'),
                originLabel: dialog.querySelector('output'),
                status: dialog.querySelector('[role=status]'), handback: dialog.querySelector('[data-return]'),
                more: dialog.querySelector('[data-more]'), menu: dialog.querySelector('[role=menu]'),
                instructionsPanel: dialog.querySelector('[data-instructions-panel]'),
                instructions: dialog.querySelector('textarea'), withInstructions: false, revisionPending: false,
                cancelInstructions: dialog.querySelector('[data-cancel-instructions]'), end: dialog.querySelector('[data-end]'),
            };
            active = run;
            const on = (target, name, listener, options = {}) => target.addEventListener(name, listener, { ...options, signal: run.listeners.signal });
            on(dialog.querySelector('[data-close]'), 'click', () => close(run));
            on(run.end, 'click', () => { void endSession(run.context); });
            on(dialog, 'cancel', (event) => { event.preventDefault(); close(run); });
            on(run.handback, 'click', () => { void handback(run); });
            const hideMenu = () => { run.menu.hidden = true; run.more.setAttribute('aria-expanded', 'false'); };
            on(run.more, 'click', () => {
                run.menu.hidden = !run.menu.hidden;
                run.more.setAttribute('aria-expanded', String(!run.menu.hidden));
                if (!run.menu.hidden) run.menu.querySelector('button').focus();
            });
            on(dialog, 'keydown', event => {
                if (event.key === 'Escape' && !run.menu.hidden) {
                    event.preventDefault(); event.stopPropagation(); hideMenu(); run.more.focus();
                }
            });
            on(dialog, 'click', event => { if (!event.target.closest('.browser-handoff-return')) hideMenu(); });
            on(dialog.querySelector('[data-revise]'), 'click', () => {
                hideMenu(); run.withInstructions = true; run.instructionsPanel.hidden = false;
                run.handback.textContent = 'Return with instructions'; controls(run); run.instructions.focus();
            });
            on(run.instructions, 'input', () => controls(run));
            on(run.cancelInstructions, 'click', () => {
                run.withInstructions = false; run.instructions.value = ''; run.instructionsPanel.hidden = true;
                run.handback.textContent = 'Return control'; controls(run); run.handback.focus();
            });
            const selectPage = (pageId) => {
                if (!current(run) || run.returning || run.busy || run.queue.length || !run.metadata) return;
                discardInput(run);
                clearPixels(run);
                run.selection = pageId;
                controls(run);
                void pump(run);
            };
            on(run.original, 'click', () => selectPage(run.view.page_id));
            on(run.signIn, 'click', () => { if (run.popupId) selectPage(run.popupId); });
            on(run.image, 'click', (event) => {
                if (!run.metadata) {
                    run.status.textContent = 'Wait for the page to update, then try again.';
                    return;
                }
                const bounds = run.image.getBoundingClientRect();
                const x = Math.floor((event.clientX - bounds.left) * run.width / bounds.width);
                const y = Math.floor((event.clientY - bounds.top) * run.height / bounds.height);
                if (x < 0 || y < 0 || x >= run.width || y >= run.height) return;
                enqueue(run, { kind: 'click', x, y, metadata: { ...run.metadata } });
                run.preview.focus({ preventScroll: true });
            });
            on(run.image, 'wheel', (event) => {
                event.preventDefault();
                if (!run.metadata) {
                    run.status.textContent = 'Wait for the page to update, then try again.';
                    return;
                }
                const delta = Math.max(-800, Math.min(800, Math.round(event.deltaY)));
                if (delta) enqueue(run, { kind: 'scroll', delta_y: delta, metadata: { ...run.metadata } });
            }, { passive: false });
            on(run.keyboard, 'compositionstart', () => { run.composing = true; });
            const textInput = () => {
                if (run.composing) return;
                const text = run.keyboard.value;
                run.keyboard.value = '';
                enqueue(run, { kind: 'text', text });
            };
            on(run.keyboard, 'compositionend', () => { run.composing = false; textInput(); });
            on(run.keyboard, 'input', textInput);
            const editingKey = (event) => {
                if (run.composing || event.isComposing) return;
                const selectAll = (event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'a' && !event.altKey && !event.shiftKey;
                if (selectAll || (EDITING_KEYS.has(event.key) && !event.ctrlKey && !event.metaKey && !event.altKey && !event.shiftKey)) {
                    event.preventDefault();
                    enqueue(run, { kind: 'key', key: selectAll ? 'SelectAll' : event.key });
                }
            };
            on(run.keyboard, 'keydown', editingKey);
            on(run.preview, 'keydown', (event) => {
                if (!current(run) || document.hidden || run.returning || !run.hasFrame) return;
                const printable = event.key.length === 1 && !event.ctrlKey && !event.metaKey && !event.altKey;
                const paste = (event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'v' && !event.altKey;
                const composition = ['Process', 'Dead', 'Unidentified', 'Compose'].includes(event.key);
                if (printable || paste || composition) {
                    // Keep non-text clicks on the page. On actual typing,
                    // native default input targets this private field without
                    // scrolling the viewer or synthesizing/replaying the key.
                    run.keyboard.focus({ preventScroll: true });
                    return;
                }
                editingKey(event);
            });
            on(document, 'visibilitychange', () => {
                if (!run.revisionPending) run.returning = false;
                run.epoch += 1;
                discardInput(run);
                clearPixels(run);
                run.request?.abort();
                controls(run);
                if (!document.hidden) void pump(run);
            });
            // DOM removal/chat switching invalidates even an in-flight fetch.
            run.observer = new MutationObserver(() => { if (!current(run)) close(run); });
            run.observer.observe(document.body, {
                childList: true, subtree: true, attributes: true,
                attributeFilter: ['class', 'style', 'hidden'],
            });
            on(window, 'pagehide', () => close(run));
            dialog.showModal();
            void pump(run);
        }

        function render(context, payload, canonical = false) {
            const view = payload.browser_handoff;
            if (!validView(view) || (context.browserHandoffSessionId && context.browserHandoffSessionId !== state.sessionId)) return;
            if (!context.messageDiv.isConnected || (context.browserStreamFinished && !canonical && ACTIVE.has(view.status))) {
                if (latest !== context && connected(latest, state.sessionId) && sameGeneration(latest.browserHandoff, view)) context = latest;
                else return;
            }
            if (context.browserHandoffUnavailableFor === view.handoff_id) return;
            context.browserHandoffSessionId = state.sessionId;
            const rank = status => ({ waiting: 0, human: 1, stopped: 2, returned: 3, expired: 3, closed: 4, cleanup_unconfirmed: 4 })[status];
            if (sameGeneration(context.browserHandoff, view) && rank(view.status) < rank(context.browserHandoff.status)) return;
            if (connected(latest, state.sessionId) && sameGeneration(latest.browserHandoff, view) &&
                rank(view.status) < rank(latest.browserHandoff.status)) return;
            const newest = !connected(latest, state.sessionId) || latest === context ||
                sameGeneration(latest.browserHandoff, view) || ACTIVE.has(view.status) || view.status === 'stopped';
            let adoptedRun = null;
            if (newest) {
                ++revision;
                lookup?.abort();
                lookup = null;
                if (recovery && recovery !== context) {
                    if (active?.context === recovery) {
                        if (connected(recovery, state.sessionId) && sameGeneration(active.view, view) &&
                            ACTIVE.has(view.status)) {
                            // Task replay replaces the temporary chat message while its viewer may already be open.
                            adoptedRun = active;
                            active.context = context;
                        } else {
                            close(active);
                        }
                    }
                    recovery.messageDiv.remove();
                    recovery = null;
                }
                latest = context;
            }
            context.browserHandoff = view;
            if (canonical && ACTIVE.has(view.status)) context.browserStreamFinished = false;
            if (!context.browserHandoffButton) {
                const button = document.createElement('button');
                button.type = 'button';
                button.className = 'ui-button-primary';
                button.addEventListener('click', () => {
                    if (context.browserHandoff?.status === 'stopped') void endSession(context);
                    else open(context, button);
                });
                context.browserHandoffButton = button;
                const notice = document.createElement('span');
                notice.setAttribute('role', 'status');
                context.artifactList.append(notice, button);
                context.browserHandoffNotice = notice;
            }
            if (adoptedRun) adoptedRun.opener = context.browserHandoffButton;
            const stopped = view.status === 'stopped';
            context.browserHandoffButton.hidden = view.status === 'returned';
            context.browserHandoffButton.textContent = stopped ? 'End browser session' : ACTIVE.has(view.status) ? 'Open browser' : 'Browser session ended';
            const pendingOtherEnd = ending && ending.sessionId !== context.browserHandoffSessionId;
            context.browserHandoffButton.disabled = Boolean(context.browserEnding || ending) || (!ACTIVE.has(view.status) && !stopped);
            context.browserHandoffNotice.setAttribute('role', 'status');
            const pendingAction = ending && (ACTIVE.has(view.status) || stopped);
            context.browserHandoffNotice.textContent = pendingAction && pendingOtherEnd
                ? 'Another browser session is still ending. Wait for that request to finish.' : pendingAction
                ? 'Ending browser session…' : stopped
                ? 'Browser paused under human control. Ask the agent to resume the handoff, or end this session.'
                : ACTIVE.has(view.status) ? HUMAN_STEPS[view.reason] || 'Complete the human step in the browser viewer, then select Return control.'
                : view.status === 'returned' ? RETURNED_NOTICE : '';
            if (active?.sessionId === state.sessionId &&
                ((sameGeneration(active.view, view) && !ACTIVE.has(view.status)) ||
                 (active.context === context && !sameGeneration(active.view, view)))) close(active);
        }

        function finish(context) {
            context.browserStreamFinished = true;
            const sessionId = context.browserHandoffSessionId;
            const target = connected(latest, sessionId) && sameGeneration(latest.browserHandoff, context.browserHandoff) ? latest : context;
            if (active?.context === target) close(active);
            if (target.browserHandoffButton) {
                target.browserStreamFinished = true;
                target.browserHandoffButton.disabled = true;
                void restore(sessionId, () => connected(target, sessionId));
            }
        }

        return Object.freeze({ render, finish, restore });
    }
    window.BrowserHandoff = Object.freeze({ create });
})(window, document);
