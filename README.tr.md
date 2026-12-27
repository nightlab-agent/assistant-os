# assistant-os

[Claude Code](https://claude.com/claude-code) için hafıza ve kendini düzeltme sistemi. Bir
klasöre klonlarsın, Claude Code'u orada açarsın; o klasör geçen sefer ne olduğunu hatırlayan ve
aynı hatayı ikinci kez yapmayan bir asistana dönüşür.

English: [README.md](README.md)

Düz Markdown ve Python hook'larından oluşur. Sunucu yok, veritabanı yok, Python standart
kütüphanesi dışında bağımlılık yok. Her şey kurduğun tek klasörün içinde durur.

## Hangi derdi çözüyor

Claude Code her oturuma hafızasız başlar. Projeyi yeniden anlatırsın, geçen hafta düzelttiğin
hatayı yine yapar, aniden kapanan oturumda yapılan iş kaybolur.

`CLAUDE.md`'ye kural yazmak, dosya kuralların atlanacağı kadar uzayana dek işe yarar. Bu sistem
başka bir yol tutuyor: **talimat tavsiyedir, hook kesindir.**

- Hatırlanması gereken, oturum başında hook ile ve ölçülmüş bir bütçeyle bağlama eklenir.
- Tekrarlanmaması gereken, komut çalışmadan önce bekçi tarafından durdurulur.
- Bunların işe yarayıp yaramadığı, sistemin kendi kayıtlarından haftalık ölçülür.

## Kurulum

Gerekenler: Claude Code, PATH'te Python 3.8+ ve git. Windows, macOS, Linux.

**Şunu Claude Code'a ver** (herhangi bir klasörde):

```text
https://github.com/ozkanerbatuhan/assistant-os adresini ev dizinimde "brain" adlı yeni bir
klasöre klonla. Sonra bana Claude Code'u o klasörün içinde açmamı söyle. O klasörün dışında
hiçbir şeyi değiştirme.
```

Ardından Claude Code'u **yeni klasörün içinde** aç. Oradaki `CLAUDE.md` sistemin henüz
kurulmadığını söyler ve `setup` skill'ini başlatır. Skill sırasıyla:

1. sistemin ne yaptığını anlatır,
2. hangi seçmeli modülleri istediğini, asistanın adını ve dilini sorar,
3. kurar: hafıza iskeleti, asıl `CLAUDE.md`, hook'lar, skill'ler,
4. her hook'u Claude Code'un çağırdığı biçimde çalıştırıp doğrular,
5. ilk hafızayı yazmak için birkaç soru sorar.

Oturumu kapat, yenisini aç. Hook'lar yalnız oturum başında yüklenir. İlk satırlarda
`[Memory - Last Session]` ve `[Machine] …` görünmeli.

Elle kurmak istersen:

```bash
git clone https://github.com/ozkanerbatuhan/assistant-os brain && cd brain
python .claude/scripts/setup.py init --assistant "Ada" --user "Sam" --language Turkish \
    --modules project-cards,scorecard,decisions,inbox,weekly-review --detach
python .claude/scripts/doctor.py
```

Türkçe kullanacaksan `.claude/installed.json` içine `"recall": {"stem": 4}` ekle: arama kelimeleri
4 harfe keser, ekli dillerde isabeti artırır (Türkçe mesajlarda ölçüldü: 4 harf %48, kesmeden %37).

Claude Code her dosya değişikliğinden önce sorar, asistan not kaydederken de. Bu klasördeki `memory/`
içine sormadan yazmasını istersen: `python .claude/scripts/setup.py allow-memory` (`off` geri alır). Kurulum
bunu sana sorar; geri kalan her şey sormaya devam eder.

### Yalnız o klasörde çalışır

Hook'lar `.claude/settings.local.json` dosyasına yazılır; Claude Code bu dosyayı yalnız o
klasörde açıldığında yükler. `~/.claude`'a, genel ayarlara ya da başka projelere hiçbir şey
yazılmaz. Öteki klasörler eskisi gibi davranır.

Tek istisna `mcp-hub` modülüdür ve işe başlamadan önce bunu söyler: genel MCP ayarını değiştirir.

`--detach`, git'teki `origin` adresini `upstream` olarak yeniden adlandırır ve oraya gönderimi
kapatır; böylece özel notların yanlışlıkla bu açık depoya gönderilemez. Yedek ya da senkron istiyorsan kendi özel
depo adresini ekle.

## Klasörde ne var

```
CLAUDE.md             asistan kim, hafıza protokolü (kurulumda üretilir, sonra senindir)
memory/
  Core.md             kimlik, sen kimsin, öncelikler
  Last-Session.md     köprü: oturum başına bir bölüm, en yenisi üstte
  Threads.md          süren hikâye hatları, her birinin tek satırlık özeti
  Rules.md            kurala dönüşen düzeltmeler
  Decisions.md        kararlar; otomatik toplanır, değişenin üstü çizilir
  Journal.md          gerçekten önemli olan birkaç şey
  lessons/            dosya başına bir ders + INDEX.md
  archive/            taşan kısım, birebir, aranmaz
notes/                bilgi ve proje notların, istediğin düzende
inbox/                ham yakalama
log/                  scriptlerin yazdığı, yalnız eklenen kayıtlar
private/              git dışı, aranmaz, bağlama girmez
.claude/              scriptler, skill'ler, modül kaydı, testler
```

## Çekirdek (hep açık)

**Oturum köprüsü.** Oturum başında `Last-Session.md`'nin en yeni bölümü, her aktif hattın özet
satırı (en yenisi önce) ve `Rules.md` bağlama eklenir. Her parça ayrı hook'tadır, çünkü Claude
Code hook başına 10.000 karakteri aşan metni tümüyle dosyaya atıp yerine önizleme koyar.
Sığmayan hat kaybolmaz, başlığıyla listelenir.

**Yarıda kesilen oturum iz bırakır.** İş sürerken asistan biten her parçayı `work_log.py add`
ile kaydeder. Altı mesaj boyunca kayıt yoksa hatırlatılır. Oturum kapatılmadan biterse bu
kayıtlardan otomatik bir bölüm derlenip `Last-Session.md`'nin başına konur. Düzgün kapatınca
(`session-close`) yerini tam bölüm alır. En çok uzun oturumlar kaybolduğu için bir Stop hook'u
transkriptin sonundan bağlam boyunu okur: 200k token'ı geçince ve sonra her +100k'da tur bir kez
durur, asistan kayıt ve ara satır yazar. Mesaja `[no-save]` yazarsan atlanır.

**Tanışma profili.** Kurulum form değil kısa bir sohbettir: adın ve sana nasıl hitap edileceği,
asistanın adı, dili ve üslubu, ne iş yaptığın, şu an ne üstünde çalıştığın, hedeflerin,
makinelerin ve klasör düzeni (`flat` ya da `numbered`: `100-Command-Center` … `900-Archive`).
Cevaplar profile (`onboarding.py`) yazılır, `memory/Core.md`'nin "About" bölümünü doldurur.
İlk gün bir soruyu atladıysan her oturum başı asistana eksik bir iki alanı uygun anda sormasını
hatırlatır; profil dolana ya da alanı reddedene kadar (`onboarding.py skip <alan>`).

**Dersler ve yerel arama.** Ders tek bir Markdown dosyasıdır: olgu, neden (olay), nasıl
uygulanır. Her mesajda yerel bir BM25 araması (model çağrısı yok, makineden dışarı bir şey
çıkmaz) eşleşen birkaç dersi ve not parçasını ekler; her biri oturumda en çok bir kez gelir.
Eşikler gerçek mesajlarla ayarlandı, sohbet cümlesi bir şey getirmez. Sır içeren dersin gövdesi
eklenmez. `visibility: private` notlar ve `private/` hiç aranmaz.

**Hüküm: ders işe yaradı mı?** Her ekleme kaydedilir. Derse hüküm verilir: `helped`,
`irrelevant`, `misled` ya da `recurred` (ders hafızadaydı, hata yine yapıldı). Oturum sonundaki
otomatik geçiş yalnız kanıt varsa `helped` yazar; "alakasız" hükmünü asla kendiliğinden yazmaz.
`lesson_tracker.py report` tekrarlayan, yanıltan, hiç işe yaramayan ve scripte dönebilecek
dersleri listeler.

**Bekçiler.** `.claude/guards.json` araç çağrısından önce ve sonra çalışan kuralları tutar:

| Bekçi | Ne yapar |
|---|---|
| Kabuk heredoc'u içinden Python ile dosya yazma (ters bölü kaçışı varsa) | engeller |
| Sahnelenen satırlarda anahtar / jeton / parola varken `git commit` | engeller |
| `git push --force` | sorar |
| `git reset --hard`, `git clean -f`, `git checkout -- …` | sorar |
| Derleme/önbellek klasörleri dışında özyinelemeli silme | sorar |
| `user.email` değeri `git_email` ayarından farklıyken `git commit` | hatırlatır |
| İş kaydı olmadan commit | hatırlatır |

Bekçi, komut ya da dosya yolu üzerinde bir düzenli ifade (ya da küçük bir Python fonksiyonu) ve
bir eylemdir: `deny`, `ask`, `remind`. Bir ders `recurred` hükmü alınca sıradaki adım onu
bekçiye çevirmektir; hataları durduran döngü budur. Her engel de tekrar olarak kaydedilir.
`.claude/installed.json` içinde `git_email` ayarlıysa (ya da `setup.py init --git-email`), başka bir
adresle yapılan commit iki adresi de gösteren bir uyarı alır; ayar yoksa hiçbir şey denetlenmez.
Bekçi araç çağrısını çökertmez: bozuk `guards.json` oturumu kilitlemez, yalnız bekçisiz bırakır.

**Makine manifesti.** `machine.py setup` bu makinede hangi araçların olduğunu ölçer. Oturum
başında bu makinede ne var ne yok, öteki makinelerinde ne var görünür. Aracı olmayan skill o
makinede kapanır. Hook ayarı tek tanım dosyasından üretilir; iki makine birbirinden kaymaz.

**Doctor ve testler.** `doctor.py` sağlığı dışarıdan gözlemle ölçer: her hook'u stdin'den JSON
vererek çalıştırır, gerçek çıktıya bakar. `test_system.py` sistemi geçici bir kopyaya
kurup uçtan uca dener. Arka plan hataları sessiz kalmaz, sonraki oturum başında gösterilir.

## Seçmeli modüller

Kurulumda seçilir; sonra `python .claude/scripts/setup.py enable|disable <modül>`.

| Modül | Ne ekler | Bedeli |
|---|---|---|
| `project-cards` | Projeleri kaydet (yol, takma ad, kural, ders). Projenin dosyasına dokununca ya da adı geçince kartı oturumda bir kez gelir. | yok |
| `scorecard` | Haftalık sonuç ölçüleri: tekrarlanan hata, bekçi engeli, ders isabeti, iz bırakmadan biten oturum. Kırmızılar oturum başında, ne yapılacağıyla birlikte. | yok |
| `decisions` | `**Decision:**` satırları toplanır; `· affects: [[Not]]` kararı notlara bağlar, bayat kalan bağlı not listelenir. | yok |
| `inbox` | Oturum başında `inbox/` sayılır; skill her notu yerine koyar, aslını arşivler. | yok |
| `weekly-review` | Tek turda bakım: tekrarlayan ders → bekçi, çelişen dersler, bayat hatlar, eski açık işler. | yok |
| `daily-log` | Oturum başına `log/daily/` kaydı. Model kipi konuşmayı hafızayla karşılaştırıp öneri bırakır. | model kipi az miktar Claude kotası harcar |
| `sync` | Oturum başında çek, sonunda commit + push; kendi özel depona. Ayrışmayı bildirir, açık şablona göndermeyi reddeder. | özel bir git deposu gerekir |
| `workers` | Uzun okuma, sayma, sınıflama, mekanik dönüşüm [OpenCode](https://opencode.ai) ya da OpenAI uyumlu bir uç üzerinden ücretsiz modellere gider. Claude planlar, doğrular, puanlar, yazar. | metin üçüncü tarafa gider; ücretsiz kotalar sınırlı |
| `mcp-hub` | Seyrek kullanılan MCP sunucuları tek yerel proxy'nin ([avelino/mcp](https://github.com/avelino/mcp)) arkasına geçer; ilk çağrıda açılır, boşta kapanır. | **genel ayarı değiştirir**: `~/.claude.json`, `~/.config/mcp/`, `~/.mcp-proxy/`, `~/.chrondb/` (yedeklenir, varsayılan kuru çalıştırma, tek komutla geri alınır) |
| `lesson-areas` | Alana özgü dersler `memory/lessons/INDEX-<alan>.md` dosyasına gider; eşleşen dosyaya (uzantı ya da `areas.json` yol deseni) dokununca o dizin oturumda bir kez gelir, `INDEX.md` ders çoğaldıkça kısa kalır. | yok |
| `brain-web` | Hafıza, dersler, iş kaydı, karne ve sağlık için salt okunur yerel web sayfası. | `127.0.0.1:8787` açar |

## Güncelleme

Yeni sürüm çıkınca oturum başında haber verilir (günde en çok bir kez, tek bir açık dosyaya
bakılır, seninle ilgili hiçbir şey gönderilmez). "Güncelle" de ya da:

```bash
python .claude/scripts/update.py check
python .claude/scripts/update.py apply
python .claude/scripts/update.py rollback    # önceki sürüme dönmek için
```

Güncelleme sistem dosyalarını değiştirir (scriptler, modül skill'leri, şablonlar, testler), yeni
bekçileri seninkilere dokunmadan ekler, hook'ları yeniden üretir ve testleri koşar. `memory/`,
`notes/`, `inbox/`, `log/`, `private/`, `CLAUDE.md` ve kendi skill'lerine dokunmaz. Değişen her
dosya önce yedeklenir.

## Gizlilik

- Telemetri yok. Ağa çıkan yerler: günlük sürüm kontrolü, `update.py apply` ve doğası gereği ağ
  işi olan modüller (`sync`, `workers`, `mcp-hub install`).
- Arama, bekçiler, karne ve kayıtlar yereldir.
- Sır: sahnelenmiş sır içeren commit engellenir; sır gibi görünen iş kaydı özeti ve amele
  istemi reddedilir; `private/` git dışıdır ve kendiliğinden okunmaz.
- `workers` verdiğin metni üçüncü tarafa gönderir. Script özel notu ve sırrı reddeder; bir
  belgenin işverenine ait olduğunu bilemez. Sen bilirsin.

## Kaldırma

`.claude/settings.local.json` dosyasını sil, hook'lar durur. Notların düz Markdown'dur, sistem
olmadan da okunur. `mcp-hub` kullandıysan önce
`python .claude/scripts/mcp_hub.py restore --apply`, `autostart --remove --apply` ve `stop`.

## Sınırlar

- Aynı olayın hook'ları paralel koşar; `sync` açıkken öteki makinedeki değişiklik bir oturum geç gelebilir.
- Arama kelime eşleşmesidir, gömme (embedding) değil. Çince ve Japonca karakter çiftleriyle eşleşir; tek
  karakterlik bir kelime ya da yalnız hiragana ile yazılmış Japonca bir kelime bulunmaz.
- Karne ölçüleri kayıtlardan sayılan vekil ölçülerdir; nereye bakılacağını gösterir, hüküm vermez.
- `mcp_placement.py` içindeki RAM ölçümü şimdilik yalnız Windows'ta.
- Ücretsiz amele modelleri kota sınırına takılır ve zaman aşımına uğrar.
- Windows 11'de denendi. macOS ve Linux kod yolları var, testler platformdan bağımsız, ama daha
  az kullanıldı. Geri bildirim iyi olur.

## Teşekkür

Oturum köprüsü, iş kaydı ve tarayıcı görünümü
[AvenoxBeyin](https://github.com/avenoxai/avenoxbeyin)'den (MIT) uyarlanarak başladı. Bu proje
başka yöne gitti: bekçiler, ders hükümleri ve tekrar takibi, karne, makine manifesti, proje
kartları, MCP hub. Hub [avelino/mcp](https://github.com/avelino/mcp)'yi (MIT) kullanır.

## Lisans

MIT. Bkz. [LICENSE](LICENSE) ve [NOTICE](NOTICE).
