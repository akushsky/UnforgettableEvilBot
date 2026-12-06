/** Bounded FIFO queue per session. Overflow is handled by the caller (outbox) — never dropped. */
export class BoundedQueue {
  constructor(max = 500) {
    this.max = max;
    this.items = [];
  }

  push(item) {
    if (this.items.length >= this.max) return false;
    this.items.push(item);
    return true;
  }

  shift() {
    return this.items.shift();
  }

  clear() {
    this.items.length = 0;
  }

  get size() {
    return this.items.length;
  }

  get length() {
    return this.items.length;
  }
}
