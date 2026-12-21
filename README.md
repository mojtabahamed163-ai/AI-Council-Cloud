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

تطبيق عربي RTL يجمع Gemini ومستشارًا متوافقًا مع واجهة OpenAI (OpenAI أو OpenRouter). الواجهة تُقدَّم من FastAPI، وتُحفظ الرسائل والإعدادات وذاكرة المشاريع في SQLite. يتولى عامل `asyncio` متابعة النقاش على الخادم، لذلك لا يعتمد على بقاء صفحة المتصفح مفتوحة ما دامت عملية الاستضافة تعمل.

> **تنبيه تشغيلي:** العامل الخلفي لا يستطيع تجاوز سكون منصة الاستضافة أو إيقافها. توثيق Hugging Face يذكر أن Spaces على العتاد المجاني تدخل السكون وتتوقف عن التنفيذ بعد فترة من عدم الاستخدام، وأن قرص Space الافتراضي مؤقت. وتوقف خدمة Render المجانية بعد 15 دقيقة بلا زيارات، كما تفقد ملفاتها المحلية عند السكون أو إعادة التشغيل. لذلك لا يضمن النشر المجاني استمرار النقاش ساعات أثناء انقطاع المستخدم عن الموقع، ولا يحافظ SQLite المحلي على البيانات هناك دون تخزين دائم. انظر قسم [قيود النشر](#قيود-النشر-والتخزين) قبل الاعتماد على الخدمة.

## وظائف التطبيق

- محادثة عربية RTL مع أدوار Gemini وChatGPT/OpenAI أو OpenRouter.
- حفظ تلقائي للرسائل، حالة المهمة، عدّاد الأدوار، الدور التالي، إعدادات النماذج، والمرفقات النصية في `chat_state.db`.
- عامل خلفي متزامن يتابع النقاش بعد إغلاق المتصفح، ويستأنف المهمة بعد إعادة تشغيل التطبيق إذا عادت قاعدة البيانات نفسها.
- إيقاف واستئناف، إيقاف عند `[TASK_DONE]`، حد وقائي للأدوار، وإعادة المحاولة بعد HTTP 429 مع انتظار 10 ثوانٍ.
- رفع ملفات PDF وTXT وMD وJSON وCSV. يستخرج الخادم نص PDF بواسطة `pypdf`.
- ذاكرة مشاريع دائمة تصل إلى المستشارين في كل طلب.
- PIN اختياري لحماية API والواجهة، ونسخة HTML مضمّنة داخل `app.py`.

## تشغيل محلي

يتطلب Python 3.11 أو أحدث.

```bash
python -m venv .venv
# Linux/macOS
source .venv/bin/activate
# Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

اختياريًا، عيّن PIN قبل التشغيل لتفعيل الحماية من أول طلب:

```bash
export APP_PIN='ضع-رمزًا-طويلًا-وفريدًا-هنا'
# Windows PowerShell: $env:APP_PIN = 'ضع-رمزًا-طويلًا-وفريدًا-هنا'
uvicorn app:app --host 127.0.0.1 --port 7860
```

افتح <http://127.0.0.1:7860>. أدخل PIN عند ظهوره، ثم افتح ⚙ لإضافة مفاتيح API. أدخل مفتاح Gemini والمفتاح الثاني. اختَر OpenAI أو OpenRouter وحدد اسم النموذج. أمثلة OpenRouter المجانية تتغير؛ استخدم اسم نموذج مجاني متاح في حسابك.

يمكن أيضًا تمرير مفاتيح عند بدء التشغيل عبر متغيرات البيئة `GEMINI_API_KEY` و`SECOND_API_KEY` و`SECOND_PROVIDER` و`SECOND_MODEL`. لا تضع المفاتيح في مستودع عام أو في صورة Docker. مفاتيح تُضاف من الواجهة تُحفظ في SQLite على الخادم، لذا احمِ ملف قاعدة البيانات والقرص الذي يحتويه.

## النشر على Hugging Face Spaces (Docker)

1. أنشئ Space جديدًا واختر **Docker**. ارفع `app.py` و`requirements.txt` و`Dockerfile` و`README.md` إلى جذر المستودع.
2. من **Settings → Variables and secrets** أضف `APP_PIN` بوصفه **Secret** قبل إتاحة رابط Space. أضف `GEMINI_API_KEY` و`SECOND_API_KEY` اختياريًا، أو أدخل المفاتيح بعد تسجيل الدخول من إعدادات التطبيق.
3. انتظر بناء الحاوية. يعرّف الـ Dockerfile المنفذ الافتراضي `7860`، ويستمع Uvicorn على `0.0.0.0`.
4. لقاعدة بيانات تبقى بعد إعادة التشغيل، اربط تخزينًا دائمًا/Storage Bucket قابلًا للكتابة عند `/data`، ثم اضبط المتغير `DATA_DIR=/data`. بلا Volume، ملف SQLite داخل الحاوية مؤقت وقد يختفي بعد توقف Space أو إعادة تشغيله.
5. اختبر تسجيل الدخول، ثم أرسل مهمة اختبارية وتحقق من ظهورها في `/api/state` ومن تغير الحالة إلى `COMPLETED`.

**التكلفة والتوفر:** تسرد وثائق Hugging Face عتاد CPU Basic بسعر ساعة صفري، لكنها تنص أيضًا على أن إنشاء Space يستخدم عتاد compute قد يتطلب خطة مدفوعة؛ قد تعتمد الإتاحة على حالة الحساب والخطة. راجع شاشة إنشاء Space وصفحة [الأسعار](https://huggingface.co/pricing). وحتى على CPU مجاني، تدخل Space في السكون بعد فترة من عدم الاستخدام، وتتوقف عن التنفيذ. يتيح التخزين المرفق حفظ SQLite، لكنه لا يمنع سكون العامل.

## النشر على Render

يمكن إنشاء **Web Service** من المستودع واستخدام Dockerfile. اضبط `PORT` عبر منصة Render (يقرأ التطبيق هذا المتغير)، واضبط `APP_PIN` كمفتاح سري. إذا كانت SQLite مطلوبة، اربط Persistent Disk مدفوعًا في مسار مثل `/var/data` واضبط `DATA_DIR=/var/data`.

خدمة Render المجانية تدخل السكون بعد 15 دقيقة بلا حركة واردة، ونظام ملفاتها مؤقت، ولا تدعم Persistent Disks. قاعدة بيانات SQLite فيها قد تُفقد عند السكون أو إعادة النشر. لذلك لا تحقق خطة Render المجانية متطلبات الاستمرار والتخزين الدائم لهذا التطبيق.

### النشر الحالي

- الخدمة المنشورة: <https://ai-council-cloud.onrender.com>.
- فحص الصحة: <https://ai-council-cloud.onrender.com/api/health>؛ تم التحقق منه بعد النشر وأعاد `HTTP 200` مع JSON يدل على سلامة التطبيق.
- مصدر النشر هو فرع `main` من هذا المستودع الخاص، باستخدام Docker وخطة Render **Free**، مع تعيين `/api/health` كمسار فحص صحة.
- تم ضبط `APP_PIN` كسر في Render، واختيار `SECOND_PROVIDER=openrouter` و`SECOND_MODEL=openrouter/free` لتوجيه الطلب إلى نموذج مجاني متاح. مفتاح OpenRouter محفوظ في متغير Render السري `OPENROUTER_API_KEY`؛ لا تُحفظ قيمة PIN أو مفاتيح API في Git.
- يقرأ التطبيق `OPENROUTER_API_KEY` مباشرةً عند اختيار OpenRouter، ويتقدم على `SECOND_API_KEY` وعلى المفتاح المحفوظ في إعدادات التطبيق. نماذج OpenRouter المجانية تخضع لحدود الاستخدام والتوفر لدى المزود؛ راجع [قائمة النماذج المجانية](https://openrouter.ai/collections/free-models).

## قيود النشر والتخزين

- **إغلاق المتصفح:** عند بقاء الخادم مستيقظًا، لا يوقف إغلاق الصفحة مهمة النقاش. تُخزّن كل إجابة مكتملة وحالة الدور التالي في SQLite.
- **إيقاف/سكون المنصة:** لا يعمل `asyncio` خلال توقف الحاوية. عند إعادة تشغيلها، يبدأ التطبيق العامل من جديد إذا كانت الحالة `RUNNING` وكانت قاعدة SQLite قد بقيت على Volume دائم. قد لا يستأنف الطلب الخارجي الذي كان جارياً لحظة الإيقاف؛ يعيد العامل طلب الدور الحالي عند التشغيل.
- **Hugging Face المجاني:** CPU Basic مدرج دون تكلفة ساعة، لكن Space قد يدخل السكون، وقرصه الافتراضي مؤقت. استمرارية النقاش أثناء غياب الزيارات غير مضمونة.
- **Render المجاني:** يوقف الخدمة بعد 15 دقيقة دون زيارات ويمسح تغييرات نظام الملفات عند السكون أو إعادة التشغيل. لا يتوفر قرص مستمر على الخطة المجانية.
- **API مباشرة:** استهلاك Gemini/OpenAI/OpenRouter يخضع لحدود وحساب المزود. ميزة الانتظار تعالج HTTP 429، لكن أخطاء المفتاح أو الرصيد توقف العامل مؤقتًا وتظهر في المحادثة.
- **السياق:** يرسل التطبيق سجل المحادثة وذاكرة المشروع والنص المستخرج من الملفات في كل استدعاء؛ مع طول السجل قد يرفض المزود الطلب بسبب حد السياق أو كلفة الاستخدام.
- **حماية PIN:** خزّن `APP_PIN` في Secrets قبل نشر رابط عام. تُخزّن كلمات PIN على هيئة hash مملح، ويستخدم المتصفح جلسة مؤقتة في `sessionStorage`. إذا لم تُعد `APP_PIN`، لا تكون الغرفة محمية عند أول تشغيل.

## متغيرات البيئة

| المتغير | الاستخدام | الافتراضي |
|---|---|---|
| `PORT` | منفذ Uvicorn | `7860` |
| `DATA_DIR` | مجلد قاعدة SQLite | `./data` داخل المشروع |
| `DB_PATH` | مسار ملف SQLite الكامل، ويتقدم على `DATA_DIR` | `$DATA_DIR/chat_state.db` |
| `APP_PIN` | PIN أولي يُخزّن hash عند إنشاء قاعدة البيانات | لا PIN |
| `GEMINI_API_KEY` | مفتاح Gemini الأولي | فارغ |
| `SECOND_API_KEY` | مفتاح OpenAI، أو مفتاح احتياطي لـ OpenRouter | فارغ |
| `OPENROUTER_API_KEY` | مفتاح OpenRouter؛ يتقدم على المفتاح الاحتياطي عند اختيار OpenRouter | فارغ |
| `SECOND_PROVIDER` | `openai` أو `openrouter` | `openai` |
| `SECOND_MODEL` | اسم النموذج الثاني | `gpt-4o-mini` |
| `TURN_DELAY` | مهلة الأدوار بالثواني، 0–30 | `4` |
| `MAX_TURNS` | الحد الوقائي، 1–30 دورًا | `12` |
| `PUBLIC_APP_URL` | ترويسة Referer لـ OpenRouter | `http://localhost` |

## Endpoints

- `GET /` — واجهة المحادثة.
- `GET /api/state` — الرسائل والحالة والإعدادات غير السرية.
- `POST /api/auth` — فحص PIN.
- `POST /api/send` — رسالة ومرفقات مستخرجة.
- `POST /api/pause` و`POST /api/resume` — إيقاف واستئناف العامل.
- `POST /api/upload?purpose=chat|memory` — استخراج مرفق أو حفظه كذاكرة دائمة.
- `POST /api/settings` و`POST /api/memory` — تحديث الإعدادات والذاكرة.
- `DELETE /api/messages` — مسح سجل المحادثة.
- `GET /api/health` — فحص صحة الخدمة.

## English quick start

1. Upload the four package files to the root of a new Hugging Face Docker Space, or deploy the Dockerfile as a Render Web Service.
2. Set `APP_PIN` as a platform secret **before** making a public URL available. Set `GEMINI_API_KEY` and `SECOND_API_KEY` as secrets, or enter them after signing in.
3. Configure `DATA_DIR` to the path of a writable persistent volume if you need SQLite to survive container restarts. On Render, persistent disks require a paid service. HF Spaces' default disk is ephemeral.
4. Open the service URL, sign in with the PIN, open Settings, choose OpenAI/OpenRouter, and set a model.
5. Start a task. The server-side worker continues while the host process is running, even after the browser disconnects. Free hosts may sleep or stop the process, so they cannot guarantee that a debate continues uninterrupted for hours.

Official platform notes: [Hugging Face Spaces overview](https://huggingface.co/docs/hub/spaces-overview), [Hugging Face Spaces storage](https://huggingface.co/docs/hub/spaces-storage), [Render free instances](https://render.com/docs/free), and [Render persistent disks](https://render.com/docs/disks).
