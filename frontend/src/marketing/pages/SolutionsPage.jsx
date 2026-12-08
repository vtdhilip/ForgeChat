import { CheckCircle2 } from 'lucide-react';
import { C, FONT } from '../../constants.js';

export default function SolutionsPage({ onNavigate, onOpenDemo }) {
  const industries = [
    {
      title: 'E-Commerce & D2C Brands',
      tag: 'Order Velocity & Retention',
      description: 'Turn WhatsApp into your primary revenue driver with automated abandoned cart recovery, shipment notifications, and instant catalog queries.',
      outcomes: ['+34% Abandoned Cart Recovery Rate', '80% Reduction in WISMO ("Where is my order") tickets', 'Instant Razorpay & Shopify payment links in chat'],
      workflow: 'Customer drops cart → WhatsApp template sent at 30 mins with 1-click discount button → AI Agent answers product sizing questions → Order completed.',
    },
    {
      title: 'Healthcare, Dental & Clinics',
      tag: 'Patient Booking & Care',
      description: 'Automate doctor appointment scheduling, reduce clinic no-shows, and deliver prescription reminders with HIPAA/data-conscious isolation.',
      outcomes: ['-52% Appointment No-Shows via WhatsApp Reminders', 'Automated symptom intake triage', 'Secure direct doctor-patient messaging handoff'],
      workflow: 'Patient texts clinic number → Automated bot offers available doctor slots → Appointment confirmed on Google Calendar → WhatsApp reminder sent 2 hours before.',
    },
    {
      title: 'Real Estate & Property Developers',
      tag: 'High-Ticket Lead Qualification',
      description: 'Capture high-intent property inquiries from Meta & Google Ads. Qualify buyers by budget and location before booking in-person site visits.',
      outcomes: ['3x Increase in scheduled site visits', 'Instant property brochure PDFs delivered via WhatsApp', 'Kanban deal pipelines synced with property sales teams'],
      workflow: 'Buyer clicks WhatsApp Ad → AI Agent inquires budget & preferred BHK → Brochure PDF sent → Qualified deal card created on Kanban → Sales rep assigned.',
    },
    {
      title: 'Education, EdTech & Universities',
      tag: 'Admissions & Student Success',
      description: 'Engage prospective students on their favorite communication channel. Automate course syllabus delivery, counseling sessions, and fee deadlines.',
      outcomes: ['45% Faster application completion rate', '24/7 Course FAQ and curriculum advisor agent', 'Automated fee reminder broadcasts with high open rates'],
      workflow: 'Student requests syllabus → Bot delivers PDF curriculum → Asks if they want academic counseling → Books 1-on-1 Zoom call directly in chat.',
    },
    {
      title: 'B2B & High-Velocity Sales Teams',
      tag: 'Pipeline Acceleration',
      description: 'Accelerate the sales cycle from weeks to hours. Engage inbound decision-makers immediately when buying intent is peak.',
      outcomes: ['<60-second response time to inbound leads', 'Direct two-way sync with Google Sheets & CRM', 'Multi-rep shared inbox with collision prevention'],
      workflow: 'Lead submits contact form → Synaptic Chat immediately initiates WhatsApp outreach → AI qualifies company size → Transfers to live rep with deal history.',
    },
    {
      title: 'Digital Marketing Agencies & Resellers',
      tag: 'Multi-Tenant Client Management',
      description: 'Manage dozens of distinct client accounts from a single deployment. Toggle feature access per client with the Super Admin Switchboard.',
      outcomes: ['Zero cross-client data leakage via coexistence schema', 'Granular quota caps (seats, AI tokens, WhatsApp lines)', 'High-margin client retainer revenue model'],
      workflow: 'Agency provisions new client organization in 30 seconds → Selects allowed modules in Switchboard → Client team logs in with dedicated workspace access.',
    },
  ];

  return (
    <div style={{ fontFamily: FONT, background: C.pageBg, color: C.text, paddingBottom: 64 }}>
      {/* Header */}
      <section style={{ padding: '64px 24px 40px', maxWidth: 1000, margin: '0 auto', textAlign: 'center' }}>
        <h1 style={{ fontSize: 'clamp(32px, 4.5vw, 48px)', fontWeight: 600, letterSpacing: '-0.02em', margin: '0 0 16px' }}>
          Proven WhatsApp workflows for every business vertical
        </h1>
        <p style={{ fontSize: 16, color: C.textSecondary, lineHeight: 1.6, maxWidth: 640, margin: '0 auto' }}>
          How retail, healthcare, real estate, and B2B sales teams use Synaptic Chat.
        </p>
      </section>

      {/* Grid of Solutions */}
      <section style={{ maxWidth: 1200, margin: '0 auto', padding: '0 24px' }}>
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(360px, 1fr))', gap: 24 }}>
          {industries.map((ind, i) => (
              <div
                key={i}
                style={{
                  background: '#ffffff',
                  borderRadius: 18,
                  border: `1px solid ${C.border}`,
                  padding: '32px 24px',
                  boxShadow: C.shadowSm,
                  display: 'flex',
                  flexDirection: 'column',
                  justifyContent: 'space-between',
                }}
              >
                <div>
                  <div style={{ marginBottom: 12 }}>
                    <span style={{ fontSize: 12, fontWeight: 600, padding: '4px 8px', borderRadius: 6, background: '#f8fafc', color: C.textSecondary, border: `1px solid ${C.border}` }}>
                      {ind.tag}
                    </span>
                  </div>

                  <h3 style={{ fontSize: 20, fontWeight: 600, margin: '0 0 8px', color: C.text }}>
                    {ind.title}
                  </h3>

                  <p style={{ fontSize: 13.5, color: C.textSecondary, lineHeight: 1.6, margin: '0 0 20px' }}>
                    {ind.description}
                  </p>

                  <div style={{ marginBottom: 20 }}>
                    <div style={{ fontSize: 12, fontWeight: 600, color: C.text, marginBottom: 8 }}>
                      Key measurable outcomes
                    </div>
                    {ind.outcomes.map((out, oi) => (
                      <div key={oi} style={{ display: 'flex', alignItems: 'center', gap: 8, fontSize: 13, color: '#15803d', fontWeight: 600, marginBottom: 4 }}>
                        <CheckCircle2 size={15} color="#16a34a" /> {out}
                      </div>
                    ))}
                  </div>

                  <div style={{ background: '#f8fafc', padding: '12px 16px', borderRadius: 10, border: `1px solid ${C.border}`, marginBottom: 24 }}>
                    <div style={{ fontSize: 12, fontWeight: 600, color: C.textSecondary, marginBottom: 4 }}>
                      Example automation flow
                    </div>
                    <div style={{ fontSize: 12.5, color: C.text, lineHeight: 1.5 }}>
                      {ind.workflow}
                    </div>
                  </div>
                </div>

                <button
                  onClick={onOpenDemo}
                  style={{
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'center',
                    gap: 8,
                    width: '100%',
                    padding: '12px',
                    borderRadius: 8,
                    border: `1px solid ${C.borderDark}`,
                    background: '#ffffff',
                    color: C.text,
                    fontSize: 13.5,
                    fontWeight: 600,
                    cursor: 'pointer',
                  }}
                >
                  Schedule Solution Walkthrough
                </button>
              </div>
          ))}
        </div>
      </section>
    </div>
  );
}
