---
title: AI Council Cloud
emoji: 🧠
colorFrom: blue
colorTo: green
sdk: docker
app_port: 7860
pinned: false
---

# مجلس الفريق التنفيذي — AI Council Cloud

تطبيق عربي RTL يجمع Gemini وChatGPT عبر اتصال مباشر بواجهة OpenAI API الرسمية. تُقدَّم الواجهة من FastAPI، وتُحفظ الرسائل وذاكرة المشاريع في SQLite. يتولى عامل `asyncio` متابعة النقاش على الخادم ما دامت عملية الاستضافة تعمل.

> **تنبيه تشغيلي:** العامل الخلفي لا يستطيع تجاوز سكون منصة الاستضافة أو إيقافها. خدمة Render المجانية تدخل السكون بعد فترة من عدم الاستخدام، كما أن نظام ملفاتها مؤقت؛ لذلك لا يضمن النشر المجاني استمرار النقاش أثناء توقف الخدمة أو بقاء SQLite بعد إعادة التشغيل. راجع قيود منصة الاستضافة قبل الاعتماد على تخزين محلي دائم.

## وظائف التطبيق

- محادثة عربية RTL بين Gemini وChatGPT.
- اتصال ChatGPT مباشر بـ `https://api.openai.com/v1/chat/completions` باستخدام النموذج الثابت `gpt-4o-mini`.
- قراءة مفتاح OpenAI حصريًا من المتغير السري `OPENAI_API_KEY`؛ لا يُحفظ مفتاح OpenAI في SQLite أو Git.
- حفظ الرسائل، حالة المهمة، عدّاد الأدوار، الدور التالي، والمرفقات النصية في `chat_state.db`.
- عامل خلفي يتابع النقاش بعد إغلاق المتصفح ويستأنف المهمة بعد إعادة التشغيل إذا بقيت قاعدة البيانات نفسها.
- إيقاف واستئناف، وإيقاف عند `[TASK_DONE]`، وحد وقائي للأدوار، وإعادة المحاولة بعد HTTP 429.
- رفع ملفات PDF وTXT وMD وJSON وCSV، واستخراج نص PDF بواسطة `pypdf`.
- ذاكرة مشاريع دائمة تصل إلى المستشارين في كل طلب، وPIN اختياري لحماية التطبيق.

## التشغيل محليًا

يتطلب Python 3.11 أو أحدث.

```bash
python -m venv .venv
# Linux/macOS
source .venv/bin/activate
# Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

يمكن ضبط المفاتيح في متغيرات البيئة قبل التشغيل:

```bash
export APP_PIN='ضع-رمزًا-طويلًا-وفريدًا-هنا'
export GEMINI_API_KEY='مفتاح-Gemini'
export OPENAI_API_KEY='مفتاح-OpenAI'
uvicorn app:app --host 127.0.0.1 --port 7860
```

افتح <http://127.0.0.1:7860>. يمكن إدخال مفتاح Gemini من إعدادات التطبيق بدل متغير البيئة. نموذج ChatGPT ثابت على `gpt-4o-mini` ولا يمكن تغييره من الواجهة.

**لا تضع مفاتيح API أو PIN في المستودع أو صورة Docker.** مفتاح OpenAI يُقرأ من `OPENAI_API_KEY` فقط. مفاتيح Gemini التي تُدخل من الواجهة تُخزن في SQLite؛ احمِ ملف قاعدة البيانات والقرص الذي يحتويه.

## النشر على Hugging Face Spaces (Docker)

1. أنشئ Space بصيغة **Docker** وارفع `app.py` و`requirements.txt` و`Dockerfile` و`README.md` إلى الجذر.
2. من **Settings → Variables and secrets** أضف `APP_PIN` و`OPENAI_API_KEY` بوصفهما **Secrets**، ويمكن إضافة `GEMINI_API_KEY` كسرّ اختياري.
3. انتظر بناء الحاوية. يعرّف Dockerfile المنفذ `7860` ويستمع Uvicorn على `0.0.0.0`.
4. لقاعدة بيانات تبقى بعد إعادة التشغيل، اربط تخزينًا دائمًا قابلًا للكتابة عند `/data` واضبط `DATA_DIR=/data`.
5. اختبر تسجيل الدخول ثم أرسل مهمة قصيرة بعد التأكد من ضبط مفتاحي Gemini وOpenAI.

قد تدخل Spaces في السكون، وقد يتطلب إنشاء Space موارد مدفوعة بحسب حالة الحساب والخطة. راجع شاشة الإنشاء وصفحة [الأسعار](https://huggingface.co/pricing).

## النشر على Render

أنشئ **Web Service** من هذا المستودع باستخدام Dockerfile. خزّن `APP_PIN` و`OPENAI_API_KEY` كمتغيرات سرية في Environment. يمكن تعيين `GEMINI_API_KEY` كسرّ اختياري أو إدخاله بعد تسجيل الدخول من إعدادات التطبيق. يقرأ التطبيق `PORT` من Render.

- الخدمة المنشورة: <https://ai-council-cloud.onrender.com>.
- فحص الصحة: <https://ai-council-cloud.onrender.com/api/health>.
- نموذج ChatGPT الافتراضي والثابت هو `gpt-4o-mini`.
- لا يتطلب تكوين OpenAI أي متغيرات `SECOND_*` أو مفاتيح احتياطية أو مزود وسيط.
- خدمة Render المجانية تدخل السكون بعد عدم النشاط ونظام ملفاتها مؤقت؛ يتطلب استمرار SQLite قرصًا دائمًا مدفوعًا.

## متغيرات البيئة

| المتغير | الاستخدام | الافتراضي |
|---|---|---|
| `PORT` | منفذ Uvicorn | يحدده Render أو `7860` |
| `DATA_DIR` | مجلد قاعدة SQLite | `./data` |
| `DB_PATH` | مسار ملف SQLite الكامل ويتقدم على `DATA_DIR` | `$DATA_DIR/chat_state.db` |
| `APP_PIN` | PIN أولي يُخزن على هيئة hash | لا PIN |
| `GEMINI_API_KEY` | مفتاح Gemini الأولي | فارغ |
| `OPENAI_API_KEY` | مفتاح OpenAI API الرسمي للمستشار الثاني | فارغ |
| `TURN_DELAY` | المهلة بين الأدوار بالثواني، 0–30 | `4` |
| `MAX_TURNS` | الحد الوقائي، 1–30 دورًا | `12` |

## قيود وتشغيل

- سكون المضيف يوقف عامل `asyncio`؛ استئناف الطلب بعد التشغيل يتطلب بقاء قاعدة SQLite نفسها.
- استهلاك Gemini وOpenAI يخضع لحدود الحساب والفوترة لدى المزودين. يعيد التطبيق المحاولة عند HTTP 429، بينما تظهر أخطاء المفتاح أو الرصيد في حالة المحادثة.
- يُرسل سجل المحادثة وذاكرة المشروع والنص المستخرج من الملفات في كل استدعاء؛ وقد تؤثر المحادثات الطويلة في حدود السياق والتكلفة.
- قبل فتح رابط عام، خزّن `APP_PIN` في Secrets. تُخزن قيمة PIN في قاعدة البيانات على هيئة hash مملح.
- عند بدء التطبيق، تُزال إعدادات المزود القديم ومفتاحه من SQLite تلقائيًا؛ ويبقى مفتاح OpenAI في متغير البيئة فقط.

## Endpoints

- `GET /` — واجهة المحادثة.
- `GET /api/state` — الرسائل والحالة والإعدادات غير السرية.
- `POST /api/auth` — فحص PIN.
- `POST /api/send` — رسالة ومرفقات مستخرجة.
- `POST /api/pause` و`POST /api/resume` — إيقاف واستئناف العامل.
- `POST /api/upload?purpose=chat|memory` — استخراج مرفق أو حفظه كذاكرة.
- `POST /api/settings` و`POST /api/memory` — تحديث الإعدادات والذاكرة.
- `DELETE /api/messages` — مسح سجل المحادثة.
- `GET /api/health` — فحص صحة الخدمة.
