import { Bot } from 'lucide-react';

export function TypingIndicator() {
  return (
    <div className="os-message-row" role="status" aria-label="NexusTech AI is thinking">
      <span className="os-ai-mark"><Bot aria-hidden="true" /></span>
      <div className="os-typing"><i /><i /><i /></div>
    </div>
  );
}
