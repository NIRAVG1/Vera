import { useState, useEffect, useRef } from 'react';
import { Send, Play, Sparkles } from 'lucide-react';
import { pushContext, tick, reply, teardown } from '../api/client';

// Pre-load dataset files via glob import
const merchantFiles = import.meta.glob('/src/data/merchants/*.json', { eager: true });
const triggerFiles = import.meta.glob('/src/data/triggers/*.json', { eager: true });
const categoryFiles = import.meta.glob('/src/data/categories/*.json', { eager: true });
const customerFiles = import.meta.glob('/src/data/customers/*.json', { eager: true });
const customerConsentByKind = {
  recall_due: 'recall_reminders',
  appointment_tomorrow: 'appointment_reminders',
  chronic_refill_due: 'refill_reminders',
  customer_lapsed_soft: 'winback_offers',
  customer_lapsed_hard: 'winback_offers',
  wedding_package_followup: 'bridal_package_followup',
  trial_followup: 'treatment_followup',
};

function getAll(files) {
  return Object.values(files).map(m => m.default || m);
}

function UrgencyBar({ level }) {
  return (
    <div className="urgency-bar">
      {[1,2,3,4,5].map(i => (
        <div key={i} className={`urgency-pip ${i <= level ? 'filled' : ''}`} />
      ))}
    </div>
  );
}

function rankPair(trigger, merchant, category, customer) {
  const payload = trigger.payload || {};
  const daysRemaining = Number(payload.days_remaining ?? merchant.subscription?.days_remaining);
  const deltaPct = Number(payload.delta_pct);
  let score = Number(trigger.urgency || 0) * 10;

  // Favor signals that are timely and directly supported by this merchant's state.
  if (['regulation_change', 'supply_alert'].includes(trigger.kind)) score += 16;
  if (trigger.kind === 'renewal_due' && Number.isFinite(daysRemaining)) {
    score += daysRemaining <= 14 ? 22 : daysRemaining <= 30 ? 12 : 0;
  }
  if (['perf_dip', 'seasonal_perf_dip'].includes(trigger.kind) && Number.isFinite(deltaPct)) {
    score += Math.min(18, Math.round(Math.abs(deltaPct) * 24));
  }
  if (trigger.kind === 'active_planning_intent' && payload.merchant_last_message) score += 15;
  if (payload.category && payload.category === category?.slug) score += 5;
  if (trigger.scope === 'customer' && customer?.merchant_id === merchant.merchant_id) score += 5;
  if (customer) {
    if (customer.state?.includes('lapsed')) score += 4;
    if (customer.preferences?.reminder_opt_in) score += 5;
    if (customer.preferences?.channel === 'whatsapp') score += 2;
  }
  if (trigger.kind === 'recall_due' && customer) score += 10;
  if (trigger.kind === 'research_digest') {
    const hasMatchingDigest = category?.digest?.some(item =>
      item.id === (payload.top_item_id || payload.digest_item_id));
    if (hasMatchingDigest) score += 8;
    if (Number(merchant.customer_aggregate?.high_risk_adult_count) > 0) score += 6;
  }

  return score;
}

function describePair({ trigger, merchant, category, customer }) {
  const payload = trigger.payload || {};
  if (trigger.kind === 'renewal_due') {
    const days = payload.days_remaining ?? merchant.subscription?.days_remaining;
    const amount = payload.renewal_amount;
    const plan = payload.plan || merchant.subscription?.plan || 'plan';
    return `${plan} plan renewal${amount ? ` at ₹${Number(amount).toLocaleString('en-IN')}` : ''}${days != null ? ` in ${days} days` : ''}.`;
  }
  if (trigger.kind === 'perf_dip') {
    const metric = payload.metric || 'performance';
    const delta = Number(payload.delta_pct);
    return Number.isFinite(delta)
      ? `${metric} is down ${Math.round(Math.abs(delta) * 100)}% over ${payload.window || 'the recent period'}.`
      : `A recent ${metric} decline needs attention.`;
  }
  if (trigger.kind === 'regulation_change' || trigger.kind === 'research_digest') {
    const id = payload.top_item_id || payload.digest_item_id;
    const item = category?.digest?.find(d => d.id === id);
    return item?.title || payload.headline || 'A relevant category update is available.';
  }
  if (trigger.kind === 'recall_due') {
    return `${customer?.identity?.name || 'A customer'} has a visit due${payload.due_date ? ` by ${payload.due_date}` : ''}.`;
  }
  if (trigger.kind === 'active_planning_intent') {
    return payload.intent_topic?.replaceAll('_', ' ') || 'A recent merchant request is ready for a useful follow-up.';
  }
  return payload.headline || payload.metric || `${trigger.kind.replaceAll('_', ' ')} is the strongest available signal.`;
}

function describeCustomerContext(customer) {
  if (!customer) return 'No customer is linked to this signal; Vera will use the merchant, category, and trigger context.';
  const relationship = customer.relationship || {};
  const services = [...new Set(relationship.services_received || [])];
  const serviceText = services.length ? services.join(', ') : 'No service history provided';
  const visits = relationship.visits_total != null ? `${relationship.visits_total} visits` : null;
  const preference = customer.preferences?.preferred_slots?.replaceAll('_', ' ');
  const language = customer.identity?.language_pref;
  const consent = customer.consent?.scope?.join(', ');
  return [
    `${customer.identity?.name || 'Linked customer'} · ${customer.state || 'status unavailable'}`,
    [visits, serviceText].filter(Boolean).join(' · '),
    [preference && `Prefers ${preference}`, language && `Language: ${language}`].filter(Boolean).join(' · '),
    consent && `Consent: ${consent}`,
  ].filter(Boolean).join(' — ');
}

export default function Compose() {
  const merchants = getAll(merchantFiles);
  const triggers = getAll(triggerFiles);
  const categories = getAll(categoryFiles);
  const customers = getAll(customerFiles);

  const [selectedMerchant, setSelectedMerchant] = useState(null);
  const [selectedTrigger, setSelectedTrigger] = useState(null);
  const [loading, setLoading] = useState(false);
  const [result, setResult] = useState(null);
  const [error, setError] = useState('');
  const [filterKind, setFilterKind] = useState('');
  const [merchantQuery, setMerchantQuery] = useState('');
  const contextVersionRef = useRef(0);

  // Conversation state
  const [convId, setConvId] = useState(null);
  const [messages, setMessages] = useState([]);
  const [replyText, setReplyText] = useState('');
  const [replying, setReplying] = useState(false);
  const [turnNumber, setTurnNumber] = useState(1);
  const chatRef = useRef(null);

  useEffect(() => {
    if (chatRef.current) chatRef.current.scrollTop = chatRef.current.scrollHeight;
  }, [messages]);

  const allKinds = [...new Set(triggers.map(t => t.kind))].sort();
  const recommendation = triggers
    .map(trigger => {
      const merchant = merchants.find(m => m.merchant_id === trigger.merchant_id);
      if (!merchant) return null;
      const category = categories.find(c => c.slug === merchant.category_slug);
      const customer = trigger.customer_id
        ? customers.find(c => c.customer_id === trigger.customer_id)
        : null;
      if (!category || (trigger.customer_id && !customer)) return null;
      if (customer && customer.merchant_id !== merchant.merchant_id) return null;
      const requiredConsent = customerConsentByKind[trigger.kind];
      if (trigger.scope === 'customer' && requiredConsent && !customer?.consent?.scope?.includes(requiredConsent)) return null;
      return { trigger, merchant, category, customer, score: rankPair(trigger, merchant, category, customer) };
    })
    .filter(Boolean)
    .sort((a, b) => b.score - a.score || Number(b.trigger.urgency || 0) - Number(a.trigger.urgency || 0) || a.trigger.id.localeCompare(b.trigger.id))[0] || null;
  const filteredTriggers = filterKind
    ? triggers.filter(t => selectedMerchant ? t.merchant_id === selectedMerchant.merchant_id && t.kind === filterKind : t.kind === filterKind)
    : (selectedMerchant ? triggers.filter(t => t.merchant_id === selectedMerchant.merchant_id) : triggers);
  const visibleMerchants = merchants.filter(m => {
    const text = `${m.identity?.name || ''} ${m.identity?.locality || ''} ${m.identity?.city || ''}`.toLowerCase();
    return text.includes(merchantQuery.trim().toLowerCase());
  });

  const handleCompose = async (pair = null) => {
    const merchant = pair?.merchant || selectedMerchant;
    const trigger = pair?.trigger || selectedTrigger;
    if (!merchant || !trigger) {
      setError('Select a merchant and a trigger first.');
      return;
    }
    const category = pair?.category || categories.find(c => c.slug === merchant.category_slug);
    const customer = trigger.customer_id
      ? pair?.customer || customers.find(c => c.customer_id === trigger.customer_id)
      : null;
    if (!category) {
      setError('Category context is missing for this merchant.');
      return;
    }
    if (trigger.customer_id && (!customer || customer.merchant_id !== merchant.merchant_id)) {
      setError('This trigger needs its linked customer context before Vera can compose.');
      return;
    }
    setSelectedMerchant(merchant);
    setSelectedTrigger(trigger);
    setLoading(true);
    setError('');
    setResult(null);
    setMessages([]);
    setConvId(null);

    try {
      // Clear all suppression + stale context so this compose always runs fresh
      await teardown();

      // Use an increasing version so re-pushed contexts are never stale-rejected.
      const ver = ++contextVersionRef.current;

      await pushContext('merchant', merchant.merchant_id, ver, merchant);
      await pushContext('category', category.slug, ver, category);
      if (customer) await pushContext('customer', customer.customer_id, ver, customer);
      await pushContext('trigger', trigger.id, ver, trigger);

      // Fire tick
      const tickResult = await tick([trigger.id]);
      const action = tickResult.actions?.[0];

      if (action) {
        setResult(action);
        setConvId(action.conversation_id);
        setTurnNumber(2);
        setMessages([{ role: 'vera', body: action.body, cta: action.cta, rationale: action.rationale }]);
      } else {
        setError('No action returned — bot returned no actions. Check bot logs.');
      }
    } catch (e) {
      setError(e?.response?.data?.detail || e.message || 'Failed to compose.');
    } finally {
      setLoading(false);
    }
  };

  const handleReply = async () => {
    if (!replyText.trim() || !convId) return;
    const msg = replyText.trim();
    setReplyText('');
    setReplying(true);

    setMessages(prev => [...prev, { role: 'merchant', body: msg }]);

    try {
      const r = await reply(
        convId,
        selectedMerchant?.merchant_id,
        selectedTrigger?.customer_id || null,
        'merchant',
        msg,
        turnNumber,
      );
      setTurnNumber(t => t + 1);

      if (r.action === 'send' && r.body) {
        setMessages(prev => [...prev, { role: 'vera', body: r.body, cta: r.cta, rationale: r.rationale }]);
      } else if (r.action === 'end') {
        setMessages(prev => [...prev, { role: 'system', body: `Conversation ended — ${r.rationale || 'graceful exit'}` }]);
      } else if (r.action === 'wait') {
        setMessages(prev => [...prev, { role: 'system', body: `Vera is waiting ${r.wait_seconds}s before following up.` }]);
      }
    } catch (e) {
      setMessages(prev => [...prev, { role: 'system', body: `Error: ${e.message}` }]);
    } finally {
      setReplying(false);
    }
  };

  return (
    <>
      <div className="page-header">
        <h1 className="page-title">Compose & Simulate</h1>
        <p className="page-sub">Vera finds the strongest merchant signal, composes the message, and carries the conversation forward.</p>
      </div>

      <div className="page-body">
        {error && <div className="alert alert-error">{error}</div>}

        {recommendation && (
          <div className="card" style={{ marginBottom: 18, borderColor: 'var(--border-glow)', background: 'var(--gradient-card)' }}>
            <div style={{ display: 'flex', justifyContent: 'space-between', gap: 20, alignItems: 'center', flexWrap: 'wrap' }}>
              <div>
                <div style={{ display: 'flex', alignItems: 'center', gap: 8, color: 'var(--vera-purple-light)', fontSize: 12, fontWeight: 700, textTransform: 'uppercase', letterSpacing: '.6px', marginBottom: 8 }}>
                  <Sparkles size={14} /> Vera’s recommended next message
                </div>
                <div style={{ fontSize: 17, fontWeight: 700, marginBottom: 5 }}>{recommendation.merchant.identity?.name}</div>
                <div style={{ color: 'var(--text-secondary)', fontSize: 13, marginBottom: 7 }}>
                  {recommendation.merchant.identity?.locality}, {recommendation.merchant.identity?.city} · {recommendation.merchant.category_slug}
                </div>
                <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 7 }}>
                  <span className="tag">{recommendation.trigger.kind.replaceAll('_', ' ')}</span>
                  <UrgencyBar level={recommendation.trigger.urgency || 0} />
                </div>
                <div style={{ color: 'var(--text-primary)', fontSize: 13 }}>{describePair(recommendation)}</div>
                <div style={{ marginTop: 10, padding: '9px 11px', borderRadius: 8, background: 'rgba(6, 182, 212, 0.08)', border: '1px solid rgba(6, 182, 212, 0.16)' }}>
                  <div style={{ color: 'var(--vera-cyan)', fontSize: 10, fontWeight: 700, textTransform: 'uppercase', letterSpacing: '.5px', marginBottom: 4 }}>
                    Customer context loaded before composing
                  </div>
                  <div style={{ color: 'var(--text-secondary)', fontSize: 12 }}>{describeCustomerContext(recommendation.customer)}</div>
                </div>
              </div>
              <button className="btn btn-primary" onClick={() => handleCompose(recommendation)} disabled={loading} style={{ padding: '12px 20px', fontSize: 14, whiteSpace: 'nowrap' }}>
                {loading ? <><div className="spinner spinner-sm" /> Composing…</> : <><Play size={15} /> Compose recommendation</>}
              </button>
            </div>
            <div style={{ color: 'var(--text-muted)', fontSize: 11, marginTop: 12 }}>
              This choice considers category voice and facts, merchant performance and subscription state, the active trigger, and linked customer status, preferences, and consent. You can still choose another scenario below.
            </div>
          </div>
        )}

        <details style={{ marginBottom: 20 }}>
          <summary style={{ cursor: 'pointer', color: 'var(--text-secondary)', fontSize: 13, padding: '8px 2px', userSelect: 'none' }}>
            Choose a specific merchant and trigger manually
          </summary>
        <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 20, marginTop: 10 }}>
          {/* Merchant picker */}
          <div className="card">
            <div className="card-title">1. Select Merchant</div>
            <div className="form-group">
              <input
                className="form-control"
                placeholder="Search merchants…"
                value={merchantQuery}
                onChange={e => setMerchantQuery(e.target.value)}
                id="merchant-search"
              />
            </div>
            <div className="scroll-list">
              {visibleMerchants.map(m => (
                <div
                  key={m.merchant_id}
                  className={`merchant-card ${selectedMerchant?.merchant_id === m.merchant_id ? 'selected' : ''}`}
                  onClick={() => { setSelectedMerchant(m); setSelectedTrigger(null); setResult(null); setMessages([]); }}
                >
                  <div className="merchant-name">{m.identity?.name}</div>
                  <div className="merchant-meta">
                    <span className="badge badge-purple">{m.category_slug}</span>
                    <span>📍 {m.identity?.locality}, {m.identity?.city}</span>
                    <span className={`badge badge-${m.subscription?.status === 'active' ? 'green' : 'amber'}`}>
                      {m.subscription?.status}
                    </span>
                  </div>
                </div>
              ))}
            </div>
          </div>

          {/* Trigger picker */}
          <div className="card">
            <div className="card-title">2. Select Trigger</div>
            <div className="form-group">
              <select
                className="form-control"
                value={filterKind}
                onChange={e => setFilterKind(e.target.value)}
              >
                <option value="">All trigger kinds</option>
                {allKinds.map(k => <option key={k} value={k}>{k}</option>)}
              </select>
            </div>
            <div className="scroll-list">
              {filteredTriggers.map(t => (
                <div
                  key={t.id}
                  className={`trigger-row ${selectedTrigger?.id === t.id ? 'selected' : ''}`}
                  onClick={() => { setSelectedTrigger(t); setResult(null); setMessages([]); }}
                >
                  <div style={{ flex: 1 }}>
                    <div style={{ fontSize: 12, fontWeight: 600, color: 'var(--text-primary)', marginBottom: 2 }}>
                      <span className="tag">{t.kind}</span>
                    </div>
                    <div style={{ fontSize: 11, color: 'var(--text-muted)', marginTop: 4 }}>
                      {t.id}
                    </div>
                  </div>
                  <UrgencyBar level={t.urgency} />
                  <span className={`badge badge-${t.scope === 'customer' ? 'pink' : 'blue'}`} style={{ color: t.scope === 'customer' ? 'var(--vera-pink)' : undefined }}>
                    {t.scope}
                  </span>
                </div>
              ))}
              {filteredTriggers.length === 0 && (
                <div style={{ color: 'var(--text-muted)', fontSize: 12, padding: 12, textAlign: 'center' }}>
                  No triggers match. Select a merchant or remove kind filter.
                </div>
              )}
            </div>
          </div>
        </div>

        {/* Action */}
        <div style={{ display: 'flex', justifyContent: 'center', marginBottom: 24, marginTop: 14 }}>
          <button
            className="btn btn-primary"
            onClick={handleCompose}
            disabled={loading || !selectedMerchant || !selectedTrigger}
            style={{ padding: '12px 32px', fontSize: 15 }}
          >
            {loading ? <><div className="spinner spinner-sm" /> Composing via Groq…</> : <><Play size={16} /> Compose Message</>}
          </button>
        </div>
        </details>

        {/* Output */}
        {(result || messages.length > 0) && (
          <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 20 }}>
            {/* Result metadata */}
            <div className="card">
              <div className="card-title">Composed Output</div>
              {result && (
                <>
                  <div style={{ marginBottom: 12 }}>
                    <div style={{ fontSize: 11, color: 'var(--text-muted)', marginBottom: 4 }}>TEMPLATE</div>
                    <span className="tag">{result.template_name}</span>
                  </div>
                  <div style={{ marginBottom: 12 }}>
                    <div style={{ fontSize: 11, color: 'var(--text-muted)', marginBottom: 4 }}>CTA</div>
                    <span className="badge badge-blue">{result.cta}</span>
                    <span className="badge badge-gray" style={{ marginLeft: 6 }}>{result.send_as}</span>
                  </div>
                  <div style={{ marginBottom: 12 }}>
                    <div style={{ fontSize: 11, color: 'var(--text-muted)', marginBottom: 4 }}>TRIGGER ID</div>
                    <div style={{ fontSize: 12, color: 'var(--vera-cyan)' }}>{result.trigger_id}</div>
                  </div>
                  <div style={{ marginBottom: 12 }}>
                    <div style={{ fontSize: 11, color: 'var(--text-muted)', marginBottom: 4 }}>CONVERSATION ID</div>
                    <div style={{ fontSize: 11, fontFamily: 'monospace', color: 'var(--text-secondary)', wordBreak: 'break-all' }}>{result.conversation_id}</div>
                  </div>
                  <div>
                    <div style={{ fontSize: 11, color: 'var(--text-muted)', marginBottom: 4 }}>RATIONALE</div>
                    <div className="rationale-box">{result.rationale || 'No rationale provided.'}</div>
                  </div>
                </>
              )}
            </div>

            {/* Conversation */}
            <div className="card" style={{ display: 'flex', flexDirection: 'column', padding: 0 }}>
              <div style={{ padding: '16px 20px', borderBottom: '1px solid var(--border)' }}>
                <div className="card-title" style={{ marginBottom: 0 }}>Live Conversation</div>
              </div>
              <div className="chat-messages" ref={chatRef}>
                {messages.length === 0 && (
                  <div className="chat-empty">Compose a message to start the conversation</div>
                )}
                {messages.map((msg, i) => (
                  <div key={i}>
                    {msg.role !== 'system' && (
                      <div className={`chat-sender`} style={{ textAlign: msg.role === 'vera' ? 'left' : 'right', marginBottom: 3 }}>
                        {msg.role === 'vera' ? '🤖 Vera' : '🏪 Merchant'}
                      </div>
                    )}
                    <div className={`chat-bubble ${msg.role}`}>{msg.body}</div>
                    {msg.rationale && msg.role === 'vera' && (
                      <div className="rationale-box" style={{ marginLeft: 8, maxWidth: '80%' }}>{msg.rationale}</div>
                    )}
                  </div>
                ))}
              </div>
              <div className="chat-input-bar">
                <textarea
                  className="form-control"
                  rows={2}
                  placeholder={convId ? "Type merchant reply…" : "Start a conversation first"}
                  value={replyText}
                  onChange={e => setReplyText(e.target.value)}
                  disabled={!convId || replying}
                  onKeyDown={e => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); handleReply(); } }}
                  style={{ minHeight: 'unset', resize: 'none' }}
                />
                <button
                  className="btn btn-primary btn-icon"
                  onClick={handleReply}
                  disabled={!convId || replying || !replyText.trim()}
                >
                  {replying ? <div className="spinner spinner-sm" /> : <Send size={15} />}
                </button>
              </div>
            </div>
          </div>
        )}
      </div>
    </>
  );
}
