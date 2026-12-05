import type { Messages } from './en-US';

export const assistantNote: Messages['assistantNote'] = {
  title: 'ส่งให้ผู้ช่วย',
  description: 'ส่งข้อความนี้พร้อมโน้ตส่วนตัวให้บอทของคุณ',
  assistant: 'ผู้ช่วย',
  choose: 'เลือกผู้ช่วย',
  note: 'โน้ต',
  defaultNote: 'จดไว้ให้เจ้าของ ตอบเฉพาะเมื่อมีอะไรที่มีประโยชน์ ไม่อย่างนั้นตอบ NO_REPLY',
  empty: 'ไม่มีบอทให้เลือกสำหรับข้อความนี้',
  loadError: 'โหลดรายชื่อผู้ช่วยไม่ได้ ลองอีกครั้งในอีกสักครู่',
  sendError: 'ส่งโน้ตไม่ได้ เปิดเมนูใหม่เพื่ออัปเดตรายชื่อผู้ช่วย',
  send: 'ส่ง',
  pending: 'กำลังส่ง…',
  missed: 'ไม่ถึง',
};
