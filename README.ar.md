<div dir="rtl">

# YouTube Playlist Downloader

تطبيق مكتبي مجاني لنظام Windows لتحميل فيديوهات وقوائم تشغيل YouTube، مع دعم الترجمتين العربية والإنجليزية.

العربية | [English](README.md)

</div>

<div dir="ltr">

![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB) ![Windows](https://img.shields.io/badge/Platform-Windows-0078D6) [![License: MIT](https://img.shields.io/badge/License-MIT-green)](LICENSE)

</div>

<div dir="rtl">

![النافذة الرئيسية أثناء تحميل قائمة تشغيل](docs/images/main-window.png)

## الميزات

- تحميل فيديو أو قائمة تشغيل أو عدة روابط دفعة واحدة بمجرد لصقها.
- اختيار الفيديوهات التي تريدها من قائمة التشغيل، مع عرض مدة كل فيديو في القائمة.
- حفظ الفيديو بجودة 1080p أو 720p أو 480p، أو حفظ الصوت بصيغة MP3.
- تشغيل حتى خمسة تحميلات في الوقت نفسه، وإضافة المزيد أثناء عملها.
- إيقاف التحميل ومتابعته لاحقاً من الملفات غير المكتملة.
- استعادة الفيديوهات غير المكتملة والروابط المعلّقة بعد إغلاق التطبيق أو إعادة التشغيل، والاحتفاظ بسجل النشاط بين الجلسات.
- إعادة تحميل الفيديوهات المكتملة بأمان؛ لا يُستبدل الملف القديم إلا بعد اكتمال التحميل الجديد.
- تحميل الترجمة بالعربية أو الإنجليزية أو بجميع اللغات، ودمج العربية والإنجليزية داخل الفيديو.
- ترجمة النص الإنجليزي إلى العربية عندما لا تتوفر ترجمة عربية.
- تخطي الفيديوهات الخاصة والمحذوفة، وإعادة محاولة ما فشل منها.

## المتطلبات

- نظام **Windows**. اختُبر على Windows 11.
- **Python 3.11 أو أحدث**.
- **FFmpeg**: مطلوب لجميع الجودات، بما فيها MP3.
- **بيئة تشغيل JavaScript** (يُوصى بها): **Deno 2.3+** أو **Node 22+** أو **Bun 1.2.11+** (مع حزمة <span dir="ltr">`yt-dlp[default]`</span> التي تثبّت <span dir="ltr">`yt-dlp-ejs`</span>). يختار التطبيق Deno أولاً ثم Node ثم Bun لدعم YouTube بالكامل، ومن دونها قد تغيب بعض الجودات. راجع [دليل yt-dlp](https://github.com/yt-dlp/yt-dlp/wiki/EJS).

## التثبيت

**1.** ثبّت Python وFFmpeg وبيئة تشغيل JavaScript (المثال أدناه يثبّت Deno؛ وإن كان لديك Node 22+ أو Bun 1.2.11+ فيمكنك تخطي تثبيت Deno):

</div>

<div dir="ltr">

```powershell
winget install Python.Python.3.13
winget install Gyan.FFmpeg
winget install DenoLand.Deno
```

</div>

<div dir="rtl">

**2.** افتح نافذة طرفية جديدة ليتعرف النظام على البرامج المثبتة.

**3.** نزّل الشيفرة. إن لم يكن لديك Git، فاختر **Code > Download ZIP** في صفحة GitHub، ثم فك الضغط وافتح الطرفية في ذلك المجلد.

</div>

<div dir="ltr">

```powershell
git clone https://github.com/FadyASadek/YouTube-Playlist-Downloader.git
cd YouTube-Playlist-Downloader
```

</div>

<div dir="rtl">

**4.** ثبّت حزم Python المطلوبة:

</div>

<div dir="ltr">

```powershell
pip install -U "yt-dlp[default]" customtkinter
```

</div>

<div dir="rtl">

**5.** شغّل التطبيق:

</div>

<div dir="ltr">

```powershell
python youtube_downloader_gui.py
```

</div>

<div dir="rtl">

أو انقر نقراً مزدوجاً على <span dir="ltr">`run.bat`</span>.

## الاستخدام

1. انسخ رابط YouTube أو أكثر واضغط **Paste**، أو استخدم <span dir="ltr">`Ctrl+V`</span> داخل حقل الرابط. تظهر الفيديوهات تلقائياً.
2. ألغِ تحديد الفيديوهات التي لا تريدها.
3. اختر **Quality** و**Subtitles**، واضغط **Change** لتغيير مجلد الحفظ.
4. اضغط **Download**.

**أثناء التحميل:** الصق رابطاً آخر واضغط **Add N videos** لإضافته إلى قائمة الانتظار. يوقف **Cancel** الجلسة، ويتابعها **Download** من الملفات غير المكتملة.

**بعد إعادة التشغيل:** تُحفظ الفيديوهات غير المكتملة والروابط المعلّقة في ملف <span dir="ltr">`queue.json`</span> بجانب <span dir="ltr">`settings.json`</span>. تحتفظ الفيديوهات التي سبق أن ضغطت لها **Download** بمجلد الحفظ والجودة وباقي خيارات التحميل، وتغيير أي منها أثناء توقف التحميل يُطبَّق على الفيديوهات المحددة. أما بقية الفيديوهات فتستخدم الإعدادات الحالية. عند فتح التطبيق مجدداً تُستعاد القائمة من دون بدء تلقائي؛ اضغط **Download** للمتابعة، أو اضغط <span dir="ltr">`Enter`</span> لتحميل الروابط المعلّقة. الضغط على **Clear** (أو إكمال جميع الفيديوهات) يحذف القائمة المحفوظة، بما في ذلك الروابط الموجودة في حقل الرابط. وإذا فتحت نافذة ثانية بينما هناك نافذة تعمل بالفعل، فستعمل بشكل طبيعي لكنها لا تستعيد القائمة المحفوظة ولا تحفظها.

**إعادة التحميل:** تبقى الفيديوهات المكتملة غير محددة مع بقاء مربع الاختيار مفعّلاً. حدّد فيديو مكتملاً أو أكثر واضغط **Download again (N)** في أعلى القائمة ثم أكّد الطلب. يحمّل التطبيق النسخة الجديدة في مجلد مؤقت داخل مجلد الحفظ ولا يستبدل الملف القديم إلا بعد اكتمال النسخة الجديدة، بما في ذلك ترجمة النص ودمج الترجمة، فيبقى الملف القديم سليماً عند الفشل أو الإلغاء.

**الجودة:** يفحص التطبيق أول فيديو محدد قبل البدء. إن لم تتوفر فيه الجودة المختارة، يتوقف ويعرض الجودات المتاحة.

**الملفات:** تُحفظ الفيديوهات بالاسم <span dir="ltr">`01 - Title.mkv`</span> حسب ترتيبها في القائمة، ويُحفظ الصوت بصيغة <span dir="ltr">`.mp3`</span>. يُحفظ الرابط الواحد مباشرة في المجلد المختار. وعند تحميل عدة روابط، أو إضافة روابط إلى قائمة موجودة، يُنشأ مجلد فرعي لكل رابط.

## الإعدادات

| الإعداد | الافتراضي | الوظيفة |
| --- | --- | --- |
| **Download at the same time** | 3 | عدد التحميلات المتزامنة، من 1 إلى 5. يُطبَّق في الجلسة التالية. |
| **Use automatic captions when no others exist** | مفعّل | يستخدم ترجمة YouTube التلقائية إذا لم تكن للفيديو ترجمة مرفوعة. |
| **Put subtitles inside the video file** | مفعّل | يضيف العربية والإنجليزية كمسارين قابلين للاختيار. |
| **Add the video's picture to the file** | معطّل | يضمّن الصورة المصغّرة. |

تعرض نافذة **Settings** أيضاً بطاقة **Versions** (إصدارات **yt-dlp** و**FFmpeg** وبيئة **JavaScript**، مع سبب عدم استخدامها إن كان الإصدار قديماً أو كانت حزمة <span dir="ltr">`yt-dlp-ejs`</span> غير مثبّتة) و**Activity log** الذي يعرض الأخطاء وتحذيرات yt-dlp. تُحفظ التفضيلات في <span dir="ltr">`settings.json`</span> بجانب ملف التطبيق، ويُحفظ سجل النشاط في <span dir="ltr">`logs/activity.log`</span> (مع نسخة احتياطية واحدة <span dir="ltr">`logs/activity.log.1`</span> عند بلوغ 2 ميجابايت)، وتُحمَّل آخر 200 سطر من سجل النشاط في نافذة **Settings** عند بدء التشغيل.

## الترجمة

الترجمة متوقفة افتراضياً (**Off**). عند اختيار **Arabic** أو **Arabic + English**، يُترجم تلقائياً أي فيديو له ترجمة إنجليزية وليست له ترجمة عربية.

> **الخصوصية:** ترسل هذه الخطوة نص الترجمة إلى Google Translate. ولا يرسل التطبيق أي شيء آخر سوى طلباته إلى YouTube.

عند اختيار **All languages**، تبقى اللغات الأخرى غير العربية والإنجليزية ملفات <span dir="ltr">`.srt`</span> بجانب الفيديو.

عند اختيار **Audio (MP3)**، تُتخطى الترجمة ما دام خيار **Put subtitles inside the video file** مفعّلاً؛ عطّله من **Settings** لحفظها ملفات <span dir="ltr">`.srt`</span> منفصلة.

## استكشاف الأخطاء وإصلاحها

| الرسالة أو العَرَض | الحل |
| --- | --- |
| <span dir="ltr">`FFmpeg is not installed or not in PATH!`</span> | نفّذ <span dir="ltr">`winget install Gyan.FFmpeg`</span> وأعد تشغيل التطبيق من طرفية جديدة، أو ضع <span dir="ltr">`ffmpeg.exe`</span> بجانب ملف التطبيق. |
| <span dir="ltr">`Selected quality not available`</span> | اختر إحدى الجودات المذكورة في الرسالة. |
| بدأ التحميل يفشل، أو ظهر HTTP 403 | يتغير YouTube كثيراً. حدّث yt-dlp: <span dir="ltr">`pip install -U "yt-dlp[default]"`</span>. |
| بعض الجودات غير موجودة | ثبّت Deno (<span dir="ltr">`winget install DenoLand.Deno`</span>) أو Node 22+ أو Bun 1.2.11+، وثبّت yt-dlp بالأمر <span dir="ltr">`pip install -U "yt-dlp[default]"`</span>. راجع بطاقة **Versions** و**Activity log** في **Settings** لمعرفة بيئة التشغيل الفعالة. |
| <span dir="ltr">`Could not load that link.`</span> | تأكد من صحة الرابط ومن أن الفيديو ليس خاصاً أو محذوفاً. |
| <span dir="ltr">`Insufficient disk space to continue.`</span> | وفّر مساحة أو اختر مجلداً آخر، ثم اضغط **Download** مجدداً. |
| أي مشكلة أخرى | انسخ **Activity log** من **Settings** و[افتح بلاغاً](https://github.com/FadyASadek/YouTube-Playlist-Downloader/issues). |

## التطوير

يتكوّن التطبيق من ملفّي <span dir="ltr">`youtube_downloader_gui.py`</span> و<span dir="ltr">`app_storage.py`</span>، ويعتمد على [yt-dlp](https://github.com/yt-dlp/yt-dlp) و[CustomTkinter](https://github.com/TomSchimansky/CustomTkinter) وFFmpeg.

جاءت أفكار دعم Node وBun، وعرض تحذيرات yt-dlp، ومدة الفيديو، وإعادة التحميل الآمن، وبطاقة الإصدارات من Kareem Elawamy.

لتشغيل الاختبارات:

</div>

<div dir="ltr">

```powershell
pip install pytest
python -m pytest tests -q
```

</div>

<div dir="rtl">

تعمل الاختبارات على خادم محلي لا على YouTube. وتحتاج إلى FFmpeg وجلسة سطح مكتب، وتستخدم الحافظة وتركيز لوحة المفاتيح أثناء عملها.

## إشعار قانوني

لا يرتبط هذا التطبيق بشركة YouTube أو Google وليس مدعوماً من أيٍّ منهما. حمّل فقط المحتوى الذي تملكه أو تملك إذناً بتحميله، والتزم بشروط خدمة YouTube وقوانين حقوق النشر المحلية.

## الترخيص

هذا المشروع متاح بموجب [رخصة MIT](LICENSE).

</div>
