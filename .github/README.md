<div dir="rtl">

# FreeCAD بواجهة Liquid Glass

نسخة شخصية معدّلة من [FreeCAD](https://github.com/FreeCAD/FreeCAD) لأجهزة Mac، أُعيد فيها تصميم واجهة المستخدم بطابع Liquid Glass من Apple. ليست نسخة رسمية من مشروع FreeCAD.

- **الأساس:** النسخة التطويرية 27.1.0dev، عند commit الأصلي [`384dc89`](https://github.com/FreeCAD/FreeCAD/commit/384dc89369ae08e02e62a3e236ad3a9e4de2ae32).
- **الفرع `main`:** الكود الأصلي بدون أي تعديل. **الفرع `liquid-glass`:** التعديلات فوقه.
- الواجهة الزجاجية ثيم اختياري. ثيمات FreeCAD الأصلية ما زالت موجودة.

> صور «قبل» مأخوذة بثيم FreeCAD Dark، وصور «بعد» بثيم Liquid Glass Dark، من نفس البناء وبنفس الملف.

## قبل وبعد

### نافذة النمذجة

الأدوات صارت في شريط ثابت بأسمائها بدل صفوف الأيقونات، واللوحات في صناديق زجاجية، وخلفية النموذج شبه شفافة.

| قبل | بعد |
| :---: | :---: |
| ![نافذة النمذجة قبل](images/liquid-glass/model-before.jpg) | ![نافذة النمذجة بعد](images/liquid-glass/model-after.jpg) |

### لوحة المهام

| قبل | بعد |
| :---: | :---: |
| ![لوحة المهام قبل](images/liquid-glass/task-before.jpg) | ![لوحة المهام بعد](images/liquid-glass/task-after.jpg) |

### صفحة البداية

| قبل | بعد |
| :---: | :---: |
| ![صفحة البداية قبل](images/liquid-glass/start-before.jpg) | ![صفحة البداية بعد](images/liquid-glass/start-after.jpg) |

### الجداول (Spreadsheet)

| قبل | بعد |
| :---: | :---: |
| ![الجداول قبل](images/liquid-glass/sheet-before.jpg) | ![الجداول بعد](images/liquid-glass/sheet-after.jpg) |

### الرسم الهندسي (TechDraw)

ورقة الرسم بقيت بيضاء عن قصد.

| قبل | بعد |
| :---: | :---: |
| ![الرسم الهندسي قبل](images/liquid-glass/drawing-before.jpg) | ![الرسم الهندسي بعد](images/liquid-glass/drawing-after.jpg) |

### الإعدادات

| قبل | بعد |
| :---: | :---: |
| ![الإعدادات قبل](images/liquid-glass/preferences-before.jpg) | ![الإعدادات بعد](images/liquid-glass/preferences-after.jpg) |

### الثيم الفاتح

![نافذة النمذجة بالثيم الفاتح](images/liquid-glass/model-light-after.jpg)

## ماذا تغيّر

**الشريط العلوي**
- شريط عنوان خاص: اسم التطبيق والملف يسارًا، والتراجع والإعادة وإعادة الحساب يمينًا.
- شريط أدوات (Ribbon) يعرض كل أداة بأيقونتها واسمها، مقسّمًا إلى مجموعات. إذا ضاق العرض يتحرك أفقيًا.
- تبويبات لأدوات بيئة العمل وأدوات View وTools، والأدوات المتكررة أيقونات في الصف الأول.

**اللوحات الجانبية**
- ‏Model وTasks وView وData في صندوق عائم بحواف دائرية وتبويبات موحّدة.
- جدول الخصائص مفتوح بالكامل بصفوف أوضح، وخانات التعديل شفافة.

**منطقة العرض ثلاثية الأبعاد**
- خلفية زجاجية (35% من لون الثيم)، والقطع نفسها لا تتغير.
- الصور المصدّرة من النموذج تحتفظ بخلفيتها الأصلية.
- مكعب الاتجاهات منفصل عن الأزرار المحيطة به.
- نمط تنقل جديد لماوس Apple: الزر الأيسر للدوران، والسحب بالأيمن للتكبير، والتمرير باللمس للتحريك.

**الشريط السفلي**
- تبويبات الملفات يسارًا، وأبعاد العرض ونمط التنقل والإشعارات وPython يمينًا.
- بدون عرض ثلاثي الأبعاد يظهر نظام الوحدات المختار مكان الأبعاد.

**بقية الواجهات**
- النوافذ والقوائم والأزرار والحقول وشاشة الإقلاع ومحاكي CAM بنفس الطابع، بثيم داكن وآخر فاتح.
- ‏Addon Manager: قائمة الأسماء في ربع النافذة والتفاصيل في الباقي.

**السرعة**
- لا يُعاد بناء القوائم التي لم تتغير عند تبديل بيئة العمل.
- أول فتح للإعدادات كان يتأخر نحو 6 ثوانٍ بسبب فحص الخطوط، وأُزيل هذا التأخير.

## التشغيل

البناء مجرَّب على macOS 27 ومعالج Apple Silicon فقط.

</div>

```bash
git submodule update --init --recursive
pixi run configure-release
pixi run build-release
pixi run freecad-release
```

<div dir="rtl">

ثم اختر من الإعدادات: General ← Theme ← ‏**Liquid Glass Dark** أو **Liquid Glass Light**، وأعد تشغيل التطبيق.

## أين الكود

| الملفات | الوظيفة |
| --- | --- |
| `src/Gui/GlassChrome.*`، `GlassChromeMac.mm` | الزجاج خلف النوافذ واللوحات والقوائم |
| `src/Gui/RibbonBar.*`، `SideScroller.*` | شريط الأدوات والتمرير الأفقي |
| `src/Gui/TitleBar.*`، `DocumentTabs.*`، `SegmentedControl.*` | شريط العنوان وتبويبات الملفات واللوحات |
| `src/Gui/View3DInventorViewer.*`، `SoCoverageBlendElement.*` | شفافية خلفية العرض ثلاثي الأبعاد |
| `src/Gui/Navigation/AppleMouseNavigationStyle.cpp` | نمط التنقل لماوس Apple |
| `src/Gui/Stylesheets/LiquidGlass.qss` وملفات `parameters/Liquid Glass *.yaml` | الألوان والأشكال |
| `src/Mod/AddonManager` | كان submodule، وصار ملفات عادية هنا لأنه معدّل |

## الاختبارات

- نجحت اختبارات Gui ‏(347) وStart ‏(11) وSpreadsheet ‏(5) وCAM ‏(172).
- من 16 اختبارًا للرسم والتحديد داخل التطبيق يفشل اثنان: `test_cubic_bezier_drag_release_is_not_stolen_when_selection_is_disabled` و`test_preselection_overrides_selection_overlay`. يفشلان بالثيم الأصلي أيضًا، ولم يُصلَحا بعد.
- لم يُجرَّب البناء على Windows أو Linux أو أجهزة Mac بمعالج Intel.

## الترخيص

نفس ترخيص FreeCAD ‏(LGPL-2.1-or-later)، انظر [LICENSE](../LICENSE). ملف README الأصلي للمشروع [هنا](../README.md).

</div>
