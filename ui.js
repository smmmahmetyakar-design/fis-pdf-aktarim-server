
        const uploadArea = document.getElementById('uploadArea');
        const fileInput = document.getElementById('fileInput');
        const refInput = document.getElementById('refInput');
        const fileList = document.getElementById('fileList');
        const processBtn = document.getElementById('processBtn');
        const compareBtn = document.getElementById('compareBtn');
        const loading = document.getElementById('loading');
        const loadingText = document.getElementById('loadingText');
        const results = document.getElementById('results');
        const cmpResults = document.getElementById('cmpResults');
        const diagResults = document.getElementById('diagResults');
        const errorMessage = document.getElementById('errorMessage');

        let selectedFiles = [];
        let engine = 'vision';

        const VERDICT_LABEL = {
            dogru: 'doğru', yakin: 'yakın', yanlis: 'yanlış',
            bos: 'boş', referans_yok: 'referans yok'
        };

        function escapeHtml(value) {
            return String(value === null || value === undefined ? '' : value)
                .replace(/&/g, '&amp;').replace(/</g, '&lt;')
                .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
        }

        function selectEngine(name) {
            engine = name;
            document.getElementById('opt-vision').classList.toggle('selected', name === 'vision');
            document.getElementById('opt-regex').classList.toggle('selected', name === 'regex');
        }

        async function loadHealth() {
            const status = document.getElementById('engineStatus');
            try {
                const response = await fetch('/health');
                const data = await response.json();
                selectEngine(data.default_engine === 'regex' ? 'regex' : 'vision');
                const vision = data.vision || {};
                const cls = vision.available ? 'up' : 'down';
                let text = vision.available
                    ? 'Yerel model hazır: ' + escapeHtml(vision.model) + ' @ ' + escapeHtml(vision.url)
                    : 'Yerel model kullanılamıyor: ' + escapeHtml(vision.message || '-');
                if (!vision.available && (vision.installed_models || []).length) {
                    text += '<br><span style="color:#999">Sunucudaki modeller: '
                         + escapeHtml(vision.installed_models.join(', ')) + '</span>';
                }
                status.innerHTML = '<span class="dot ' + cls + '"></span>' + text;
                if (!vision.available) { selectEngine('regex'); }
            } catch (e) {
                status.innerHTML = '<span class="dot down"></span>Durum alınamadı';
            }
        }

        loadHealth();

        // Drag and drop
        uploadArea.addEventListener('click', () => fileInput.click());
        uploadArea.addEventListener('dragover', (e) => {
            e.preventDefault();
            uploadArea.classList.add('dragover');
        });
        uploadArea.addEventListener('dragleave', () => {
            uploadArea.classList.remove('dragover');
        });
        uploadArea.addEventListener('drop', (e) => {
            e.preventDefault();
            uploadArea.classList.remove('dragover');
            handleFiles(e.dataTransfer.files);
        });

        fileInput.addEventListener('change', (e) => {
            handleFiles(e.target.files);
        });

        function handleFiles(files) {
            selectedFiles = Array.from(files);
            updateFileList();
            errorMessage.style.display = 'none';
            results.classList.remove('show');
            cmpResults.classList.remove('show');
            diagResults.classList.remove('show');
        }

        function updateFileList() {
            fileList.innerHTML = '';
            selectedFiles.forEach((file, index) => {
                const item = document.createElement('div');
                item.className = 'file-item';
                item.innerHTML = `
                    <span class="filename">${file.name}</span>
                    <span class="size">${(file.size / 1024).toFixed(1)} KB</span>
                    <button class="file-item remove" onclick="removeFile(${index})">Sil</button>
                `;
                fileList.appendChild(item);
            });

            processBtn.disabled = selectedFiles.length === 0;
            compareBtn.disabled = selectedFiles.length === 0;
            document.getElementById('diagBtn').disabled = selectedFiles.length === 0;
        }

        function removeFile(index) {
            selectedFiles.splice(index, 1);
            updateFileList();
        }

        function clearFiles() {
            selectedFiles = [];
            fileInput.value = '';
            refInput.value = '';
            updateFileList();
            results.classList.remove('show');
            cmpResults.classList.remove('show');
            diagResults.classList.remove('show');
            errorMessage.style.display = 'none';
        }

        function buildFormData(includeReference) {
            const formData = new FormData();
            selectedFiles.forEach(file => formData.append('files', file));
            if (includeReference && refInput.files.length > 0) {
                formData.append('referans', refInput.files[0]);
            }
            return formData;
        }

        async function processFiles() {
            if (selectedFiles.length === 0) {
                showError('Lütfen dosya seçin');
                return;
            }

            loadingText.textContent = engine === 'vision'
                ? 'Fişler yerel modele gönderiliyor (fiş başına 10-60 sn sürebilir)...'
                : 'Fişler OCR ile işleniyor...';
            loading.classList.add('show');
            errorMessage.style.display = 'none';
            cmpResults.classList.remove('show');

            try {
                const formData = buildFormData(false);
                formData.append('engine', engine);

                const response = await fetch('/api/process', {
                    method: 'POST',
                    body: formData
                });

                if (!response.ok) {
                    const error = await response.json();
                    throw new Error(error.detail || 'İşlem başarısız');
                }

                const data = await response.json();
                showResults(data);

            } catch (error) {
                showError(error.message);
            } finally {
                loading.classList.remove('show');
            }
        }

        async function compareEngines() {
            if (selectedFiles.length === 0) {
                showError('Lütfen dosya seçin');
                return;
            }

            loadingText.textContent = 'Fişler iki motordan geçiriliyor, bu biraz sürebilir...';
            loading.classList.add('show');
            errorMessage.style.display = 'none';
            results.classList.remove('show');

            try {
                const formData = buildFormData(true);
                formData.append('motorlar', 'regex,vision');

                const response = await fetch('/api/karsilastir', {
                    method: 'POST',
                    body: formData
                });

                if (!response.ok) {
                    const error = await response.json();
                    throw new Error(error.detail || 'Karşılaştırma başarısız');
                }

                showComparison(await response.json());

            } catch (error) {
                showError(error.message);
            } finally {
                loading.classList.remove('show');
            }
        }

        async function runDiagnostic() {
            if (selectedFiles.length === 0) {
                showError('Lütfen dosya seçin');
                return;
            }

            loadingText.textContent = 'İlk fiş teşhis için modele gönderiliyor...';
            loading.classList.add('show');
            errorMessage.style.display = 'none';
            results.classList.remove('show');
            cmpResults.classList.remove('show');

            try {
                const formData = new FormData();
                formData.append('files', selectedFiles[0]);

                const response = await fetch('/api/vision-test', {
                    method: 'POST',
                    body: formData
                });

                const data = await response.json();
                if (!response.ok && !data.result) {
                    const detail = data.detail
                        || (data.vision && data.vision.message)
                        || 'Teşhis başarısız';
                    throw new Error(detail);
                }

                const result = data.result || {};
                const verdict = document.getElementById('diagVerdict');
                let html = '';
                if (result.error) {
                    html += '<div class="note">❌ ' + escapeHtml(result.error) + '</div>';
                }
                if (result.verdict) {
                    const alarm = result.verdict.indexOf('DİKKAT') !== -1;
                    html += '<div class="note"' + (alarm ? '' :
                        ' style="background:#e8f5e9;border-left-color:#4CAF50;color:#2e7d32"')
                        + '>' + escapeHtml(result.verdict) + '</div>';
                }
                if (result.valid === true) {
                    html += '<div class="note" style="background:#e8f5e9;'
                         + 'border-left-color:#4CAF50;color:#2e7d32">✓ Bu fiş geçerli bir '
                         + 'satır üretiyor (' + result.field_count + '/9 alan).</div>';
                } else if (result.field_count !== undefined) {
                    html += '<div class="note">⚠️ Bu fiş geçerli satır üretmiyor ('
                         + result.field_count + '/9 alan).</div>';
                }
                if ((result.dropped_as_impossible || []).length) {
                    html += '<div class="note">Elenen imkânsız tutarlar: '
                         + escapeHtml(result.dropped_as_impossible.join(', ')) + '</div>';
                }
                if (Object.keys(result.rejected_by_cleaners || {}).length) {
                    html += '<div class="note">Modelin verdiği ama reddedilen değerler: '
                         + escapeHtml(JSON.stringify(result.rejected_by_cleaners)) + '</div>';
                }
                verdict.innerHTML = html;
                document.getElementById('diagJson').textContent =
                    JSON.stringify(data.result || data, null, 2);
                diagResults.classList.add('show');

            } catch (error) {
                showError(error.message);
            } finally {
                loading.classList.remove('show');
            }
        }

        function showResults(data) {
            const summary = data.summary;
            document.getElementById('resultsTitle').textContent =
                '✓ İşlem Tamamlandı — ' + (data.engine === 'vision' ? 'yerel model' : 'OCR + kural');
            document.getElementById('extractedCount').textContent = summary.extracted;
            document.getElementById('skippedCount').textContent = summary.skipped;
            document.getElementById('durationValue').textContent =
                summary.duration !== null && summary.duration !== undefined ? summary.duration : '-';

            const notesBox = document.getElementById('engineNotes');
            notesBox.innerHTML = (summary.notes || [])
                .map(note => '<div class="note">⚠️ ' + escapeHtml(note) + '</div>').join('');

            const skippedDetails = document.getElementById('skippedDetails');
            let detailsHtml = '';

            if (summary.extracted_details && summary.extracted_details.length > 0) {
                detailsHtml += '<div class="skipped-list"><strong>Çıkarılan fişler:</strong>';
                summary.extracted_details.forEach(item => {
                    const vals = Object.entries(item.values)
                        .map(([k, v]) => escapeHtml(k) + ': ' + escapeHtml(v)).join(', ');
                    const raw = item.engine === 'vision' ? 'Model' : 'OCR';
                    const flag = item.coklu_kdv
                        ? ' <span style="color:#e65100">[çoklu KDV — elle kontrol]</span>' : '';
                    const took = item.duration ? ' · ' + item.duration + ' sn' : '';
                    detailsHtml += '<div class="skipped-item" style="border-left-color:#4CAF50">'
                        + '<strong>' + escapeHtml(item.file) + '</strong> ('
                        + item.field_count + '/9' + took + ')' + flag + ': ' + vals
                        + '<br><span style="color:#999;font-size:11px">' + raw + ': "'
                        + escapeHtml(item.ocr_preview) + '"</span></div>';
                });
                detailsHtml += '</div>';
            }

            if (summary.skipped_details.length > 0) {
                detailsHtml += '<div class="skipped-list"><strong>Atlanmış dosyalar:</strong>';
                summary.skipped_details.forEach(item => {
                    detailsHtml += '<div class="skipped-item"><strong>' + escapeHtml(item.file)
                        + '</strong>: ' + escapeHtml(item.reason) + '</div>';
                });
                detailsHtml += '</div>';
            }

            skippedDetails.innerHTML = detailsHtml;

            const downloadLink = document.getElementById('downloadLink');
            downloadLink.href = data.csv_url;
            downloadLink.download = data.csv_filename;

            results.classList.add('show');
        }

        function engineLabel(name) {
            return name === 'vision' ? 'Yerel model' : 'OCR + kural';
        }

        function showComparison(data) {
            const warnings = document.getElementById('cmpWarnings');
            let warnHtml = (data.warnings || [])
                .map(w => '<div class="note">⚠️ ' + escapeHtml(w) + '</div>').join('');
            Object.keys(data.results || {}).forEach(name => {
                const result = data.results[name];
                (result.notes || (result.summary && result.summary.notes) || []).forEach(note => {
                    warnHtml += '<div class="note">⚠️ ' + escapeHtml(engineLabel(name)) + ': '
                             + escapeHtml(note) + '</div>';
                });
            });
            if (!data.reference_rows) {
                warnHtml += '<div class="note">ℹ️ Referans CSV verilmedi — puanlama yapılmadı, '
                         + 'sadece iki motorun çıktısı yan yana karşılaştırıldı.</div>';
            }
            warnings.innerHTML = warnHtml;

            // Scoreboard: one card per engine
            const available = Object.keys(data.results).filter(n => data.results[n].available);
            let best = null;
            available.forEach(name => {
                const score = data.results[name].score;
                if (score && score.accuracy !== null &&
                    (best === null || score.accuracy > data.results[best].score.accuracy)) {
                    best = name;
                }
            });

            document.getElementById('cmpScoreboard').innerHTML = available.map(name => {
                const result = data.results[name];
                const summary = result.summary || {};
                const score = result.score;
                const isBest = best === name && available.length > 1;
                let body;
                if (score && score.accuracy !== null) {
                    body = '<div class="big">' + score.accuracy + '%</div>'
                         + '<div class="sub">' + score.correct_fields + '/' + score.scored_fields
                         + ' alan doğru'
                         + (score.close_fields ? ' · ' + score.close_fields + ' yakın' : '')
                         + '</div>'
                         + '<div class="sub">' + score.fully_correct_rows + '/' + score.scored_rows
                         + ' fiş tamamen doğru</div>';
                } else {
                    body = '<div class="big">' + (summary.extracted || 0) + '</div>'
                         + '<div class="sub">fiş çıkarıldı · ' + (summary.skipped || 0) + ' atlandı</div>';
                }
                return '<div class="scorecard' + (isBest ? ' win' : '') + '">'
                    + '<h5>' + escapeHtml(engineLabel(name))
                    + (summary.model ? ' <span style="color:#999;font-weight:400">('
                        + escapeHtml(summary.model) + ')</span>' : '')
                    + '</h5>' + body
                    + '<div class="sub">süre: ' + (summary.duration !== undefined ? summary.duration : '-')
                    + ' sn</div></div>';
            }).join('');

            // Download links
            let linksHtml = available.map(name =>
                '<a class="download-btn" style="margin-right:8px" href="'
                + escapeHtml(data.results[name].csv_url) + '">'
                + escapeHtml(engineLabel(name)) + ' CSV</a>').join('');
            if (data.comparison_csv_url) {
                linksHtml += '<a class="download-btn" style="background:#5c6bc0" href="'
                    + escapeHtml(data.comparison_csv_url) + '">Karşılaştırma CSV</a>';
            }
            document.getElementById('cmpLinks').innerHTML = linksHtml;

            // Per-field accuracy table
            const fieldTable = document.getElementById('cmpFieldTable');
            const scored = available.filter(n => data.results[n].score);
            if (scored.length) {
                const fields = Object.keys(data.results[scored[0]].score.per_field);
                let html = '<table class="cmp"><thead><tr><th>Alan</th>'
                    + scored.map(n => '<th>' + escapeHtml(engineLabel(n)) + '</th>').join('')
                    + '</tr></thead><tbody>';
                fields.forEach(field => {
                    html += '<tr><td><strong>' + escapeHtml(field) + '</strong></td>';
                    scored.forEach(name => {
                        const stats = data.results[name].score.per_field[field];
                        const total = stats.dogru + stats.yakin + stats.yanlis + stats.bos;
                        const pct = total ? Math.round(stats.dogru / total * 100) : null;
                        html += '<td class="num">' + (pct === null ? '-' : pct + '%')
                             + ' <span style="color:#999">(' + stats.dogru + '/' + total + ')</span>'
                             + (stats.yakin ? ' <span style="color:#f57c00">~' + stats.yakin + '</span>' : '')
                             + (stats.bos ? ' <span style="color:#999">boş:' + stats.bos + '</span>' : '')
                             + '</td>';
                    });
                    html += '</tr>';
                });
                html += '</tbody></table>';
                fieldTable.innerHTML = '<h4 style="margin:14px 0 8px">Alan bazında doğruluk</h4>' + html;
            } else {
                fieldTable.innerHTML = '';
            }

            // Problem rows: only where an engine got something wrong or missed it
            const rowTable = document.getElementById('cmpRowTable');
            if (scored.length) {
                const byLabel = {};
                scored.forEach(name => {
                    data.results[name].score.rows.forEach(row => {
                        byLabel[row.file] = byLabel[row.file] || {};
                        byLabel[row.file][name] = row.fields;
                    });
                });

                let html = '';
                let problemCount = 0;
                Object.keys(byLabel).forEach(label => {
                    const perEngine = byLabel[label];
                    const fields = Object.keys(perEngine[scored[0]] || {});
                    const bad = fields.filter(field => scored.some(name => {
                        const cell = (perEngine[name] || {})[field];
                        return cell && (cell.sonuc === 'yanlis' || cell.sonuc === 'bos');
                    }));
                    if (!bad.length) { return; }
                    problemCount += 1;
                    html += '<tr><td colspan="' + (scored.length + 2)
                         + '" style="background:#fafafa"><strong>' + escapeHtml(label)
                         + '</strong></td></tr>';
                    bad.forEach(field => {
                        const reference = ((perEngine[scored[0]] || {})[field] || {}).beklenen || '';
                        html += '<tr><td>' + escapeHtml(field) + '</td>';
                        scored.forEach(name => {
                            const cell = (perEngine[name] || {})[field] || {};
                            html += '<td class="v-' + escapeHtml(cell.sonuc || 'bos') + '">'
                                 + escapeHtml(cell.bulunan || '—')
                                 + '<br><span style="font-size:10px;color:#777">'
                                 + escapeHtml(VERDICT_LABEL[cell.sonuc] || cell.sonuc || '')
                                 + '</span></td>';
                        });
                        html += '<td><strong>' + escapeHtml(reference) + '</strong></td></tr>';
                    });
                });

                if (problemCount) {
                    rowTable.innerHTML = '<h4 style="margin:18px 0 8px">Hatalı alanlar ('
                        + problemCount + ' fiş)</h4>'
                        + '<table class="cmp"><thead><tr><th>Alan</th>'
                        + scored.map(n => '<th>' + escapeHtml(engineLabel(n)) + '</th>').join('')
                        + '<th>Referans</th></tr></thead><tbody>' + html + '</tbody></table>';
                } else {
                    rowTable.innerHTML = '<div class="note" style="background:#e8f5e9;'
                        + 'border-left-color:#4CAF50;color:#2e7d32">✓ Puanlanan tüm alanlar doğru.</div>';
                }
            } else {
                rowTable.innerHTML = '';
            }

            cmpResults.classList.add('show');
        }

        function showError(message) {
            errorMessage.textContent = '❌ Hata: ' + message;
            errorMessage.style.display = 'block';
        }
    