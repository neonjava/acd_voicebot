import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { App } from '../App';
import { FixtureSessionClient } from '../services/sessionClient';
import { Mascot, STATE_LABELS } from '../components/Mascot';
import { getCompanionBounds } from '../../electron/bounds';
import { validateEventEnvelope, validateTurnResponse, validateCaptureStatus } from '../utils/validation';
import { TurnResponse, CaptureState, CompanionState } from '../types/contracts';

describe('Week 4 Companion: Stress, Failure, Regression & Golden Test Suite', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  describe('1. Stress Testing: Rapid Turn Submissions & Concurrent Interactions', () => {
    it('handles multiple rapid turn submissions without dropping state or crashing', async () => {
      const client = new FixtureSessionClient();
      render(<App customClient={client} initialExpanded={true} />);

      const input = screen.getByTestId('turn-input');
      const submit = screen.getByTestId('turn-submit');

      // Submit first turn
      fireEvent.change(input, { target: { value: "what's using the most ram?" } });
      fireEvent.click(submit);

      await waitFor(() => {
        expect(screen.getByText(/Chrome is using the most memory, about 3\.1 GB/)).toBeInTheDocument();
      });

      // Submit second turn rapidly
      fireEvent.change(input, { target: { value: 'open my attendance page' } });
      fireEvent.click(submit);

      // Verify UI settles into the proposal turn without crashing
      await waitFor(() => {
        expect(screen.getByTestId('turn-proposal')).toHaveTextContent('open my attendance page');
      });
      expect(screen.queryByTestId('turn-answer')).not.toBeInTheDocument();
      expect(screen.getByTestId('approval-dialog')).toBeInTheDocument();
    });

    it('tolerates repeated rapid clicks on Listen trigger button', async () => {
      const client = new FixtureSessionClient();
      render(<App customClient={client} initialExpanded={true} />);

      const listenBtn = screen.getByTestId('listen-button');
      for (let i = 0; i < 5; i++) {
        fireEvent.click(listenBtn);
      }

      await waitFor(() => {
        expect(screen.getByText(/Listening \("Hey Jarvis"\)/i)).toBeInTheDocument();
      });
    });
  });

  describe('2. Failure & Resilience: Reconnect, Stream Errors & Network Recoveries', () => {
    it('surfaces backend failures gracefully on rejected turn request', async () => {
      const client = new FixtureSessionClient();
      vi.spyOn(client, 'createTurn').mockRejectedValueOnce(new Error('Network gateway timeout'));

      render(<App customClient={client} initialExpanded={true} />);

      const input = screen.getByTestId('turn-input');
      fireEvent.change(input, { target: { value: 'test network fail' } });
      fireEvent.click(screen.getByTestId('turn-submit'));

      await waitFor(() => {
        expect(screen.getAllByText(/Network gateway timeout/i).length).toBeGreaterThan(0);
        expect(screen.getAllByRole('alert').length).toBeGreaterThan(0);
      });
    });

    it('handles unexpected malformed JSON response safely in turn validator', () => {
      expect(() => validateTurnResponse(null)).toThrow('TurnResponse must be an object');
      const ids = { session_id: 's1', turn_id: 't1' };
      expect(() => validateTurnResponse({})).toThrow('TurnResponse missing non-empty "session_id"');
      expect(() => validateTurnResponse({ ...ids })).toThrow('Unknown TurnResponse kind');
      expect(() => validateTurnResponse({ ...ids, kind: 'unknown_kind' })).toThrow('Unknown TurnResponse kind');
      expect(() => validateTurnResponse({ ...ids, kind: 'answer' })).toThrow('a answer turn needs its answer field');
      expect(() => validateTurnResponse({ ...ids, kind: 'proposal' })).toThrow('a proposal turn needs its proposal field');
      expect(() =>
        validateTurnResponse({ ...ids, kind: 'answer', answer: 'ok', approvals: [{ approval_id: 'a' }] })
      ).toThrow();
    });

    it('handles unexpected or invalid event envelope payloads gracefully', () => {
      expect(() => validateEventEnvelope(null, 'test-stream')).toThrow('Event envelope must be an object');
      expect(() => validateEventEnvelope({ event_type: 'invalid.event' }, 'test-stream')).toThrow('Event envelope missing valid "event_id"');
      expect(() =>
        validateEventEnvelope(
          {
            event_id: 'e1',
            event_type: 'browser.action',
            schema_version: '1.0',
            timestamp: '2026-11-24T00:00:00Z',
            session_id: 's1',
            correlation_id: 'c1',
            producer: 'p1',
            payload: { action: { action_id: 'a1', session_id: 's1', kind: 'click' }, ok: true }, // click without ref
          },
          's1'
        )
      ).toThrow(/ref/);
      expect(() =>
        validateEventEnvelope(
          {
            event_id: 'e2',
            event_type: 'browser.action',
            schema_version: '1.0',
            timestamp: '2026-11-24T00:00:00Z',
            session_id: 's1',
            correlation_id: 'c1',
            producer: 'browser',
            payload: { action: { action_id: 'a2', session_id: 's1', kind: 'read_page' }, ok: true, error_code: 'X' },
          },
          's1'
        )
      ).toThrow('browser.action payload needs ok=true or an error_code, not both');
    });

    it('validates capture status enum strictly', () => {
      const states: CaptureState[] = ['idle', 'listening', 'capturing', 'paused', 'stopped'];
      states.forEach((state) => {
        const status = { session_id: 's1', state, source: 'mock', wake_required: true, wake_word: 'hey jarvis' };
        expect(validateCaptureStatus(status, 's1').state).toBe(state);
      });
      const base = { session_id: 's1', source: 'mock', wake_required: true };
      expect(() => validateCaptureStatus({ ...base, state: 'recording' })).toThrow('CaptureStatus has invalid state "recording"');
      expect(() => validateCaptureStatus({ ...base, state: 'idle', source: 'file' })).toThrow('source must be mock or mic');
      expect(() => validateCaptureStatus({ ...base, state: 'idle' }, 'other')).toThrow();
    });
  });

  describe('3. Multi-Monitor & Extreme Bounds Edge Cases', () => {
    it('calculates companion bounds correctly with negative monitor origins (left/top monitors)', () => {
      const display = {
        x: -1920,
        y: -1080,
        width: 1920,
        height: 1080,
      };

      // Collapsed: 72x72 at bottom-right
      const collapsed = getCompanionBounds(display, false);
      expect(collapsed).toEqual({
        x: -1920 + 1920 - 72, // -72
        y: -1080 + 1080 - 72, // -72
        width: 72,
        height: 72,
      });

      // Expanded: 380x320 at bottom-right
      const expanded = getCompanionBounds(display, true);
      expect(expanded).toEqual({
        x: -1920 + 1920 - 380, // -380
        y: -1080 + 1080 - 320, // -320
        width: 380,
        height: 320,
      });
    });

    it('clamps gracefully when display workArea is smaller than expanded bounds', () => {
      const smallDisplay = {
        x: 0,
        y: 0,
        width: 300,
        height: 250,
      };

      const expanded = getCompanionBounds(smallDisplay, true);
      expect(expanded.width).toBe(300);
      expect(expanded.height).toBe(250);
      expect(expanded.x).toBe(0);
      expect(expanded.y).toBe(0);
    });

    it('respects taskbar offsets when workArea differs from display bounds', () => {
      const displayWithTaskbar = {
        x: 0,
        y: 0,
        width: 1920,
        height: 1080,
        workArea: {
          x: 0,
          y: 0,
          width: 1920,
          height: 1040, // 40px taskbar at bottom
        },
      };

      const collapsed = getCompanionBounds(displayWithTaskbar, false);
      expect(collapsed.y).toBe(1040 - 72);
      expect(collapsed.x).toBe(1920 - 72);

      const expanded = getCompanionBounds(displayWithTaskbar, true);
      expect(expanded.y).toBe(1040 - 320);
      expect(expanded.x).toBe(1920 - 380);
    });
  });

  describe('4. Regression: Zero Execution Guarantee across Sequential Cycles', () => {
    it('guarantees execution count remains strictly 0 across repeated rejections', async () => {
      const client = new FixtureSessionClient();
      render(<App customClient={client} initialExpanded={true} />);

      const input = screen.getByTestId('turn-input');
      const submit = screen.getByTestId('turn-submit');

      // Cycle 1: Request and reject
      fireEvent.change(input, { target: { value: 'open my attendance page' } });
      fireEvent.click(submit);

      await waitFor(() => {
        expect(screen.getByTestId('approval-dialog')).toBeInTheDocument();
      });

      const rejectBtns = screen.getAllByRole('button', { name: /reject/i });
      fireEvent.click(rejectBtns[0]);

      await waitFor(() => {
        expect(screen.queryByTestId('approval-dialog')).not.toBeInTheDocument();
      });
      expect(client.getExecutionCount()).toBe(0);
      expect(screen.getByText(/Step execution prevented/i)).toBeInTheDocument();

      // Cycle 2: Request again and reject via Escape key
      fireEvent.change(input, { target: { value: 'open my attendance page' } });
      fireEvent.click(submit);

      await waitFor(() => {
        expect(screen.getByTestId('approval-dialog')).toBeInTheDocument();
      });

      const dialogs = screen.getAllByRole('dialog');
      fireEvent.keyDown(dialogs[0], { key: 'Escape' });

      await waitFor(() => {
        expect(screen.queryByTestId('approval-dialog')).not.toBeInTheDocument();
      });
      expect(client.getExecutionCount()).toBe(0);
    });
  });

  describe('5. Golden UI & Mascot State Machine Tests', () => {
    it('renders every companion state with its own class and a distinct readable label', () => {
      const states: CompanionState[] = ['idle', 'listening', 'thinking', 'working', 'done', 'error'];
      states.forEach((state) => {
        const { unmount } = render(<Mascot state={state} />);
        const knot = screen.getByTestId('companion-knot');
        expect(knot).toHaveAttribute('data-state', state);
        expect(knot).toHaveClass(`knot-${state}`);
        // Decorative: the label lives on the owning control, not the glyph.
        expect(knot).toHaveAttribute('aria-hidden', 'true');
        unmount();
      });
      const labels = states.map((st) => STATE_LABELS[st]);
      expect(new Set(labels).size).toBe(states.length);
      labels.forEach((l) => expect(l.trim().length).toBeGreaterThan(0));
    });

    it('renders answer with multiple source citations cleanly', async () => {
      const client = new FixtureSessionClient();
      vi.spyOn(client, 'createTurn').mockImplementationOnce(async (sessionId: string) => {
        const answer: TurnResponse = {
          session_id: sessionId,
          turn_id: 'turn-golden',
          kind: 'answer',
          answer: 'System memory is currently 65% utilized.',
          source_ids: ['psutil', 'system monitor', 'Activity Tracer'],
          approvals: [],
          spoken_text: 'System memory is sixty-five percent utilized.',
        };
        return answer;
      });

      render(<App customClient={client} initialExpanded={true} />);

      const input = screen.getByTestId('turn-input');
      fireEvent.change(input, { target: { value: 'check ram utilization' } });
      fireEvent.click(screen.getByTestId('turn-submit'));

      await waitFor(() => {
        expect(screen.getByText('System memory is currently 65% utilized.')).toBeInTheDocument();
        expect(screen.getByText('psutil')).toBeInTheDocument();
        expect(screen.getByText('system monitor')).toBeInTheDocument();
        expect(screen.getByText('Activity Tracer')).toBeInTheDocument();
      });
    });
  });
});
