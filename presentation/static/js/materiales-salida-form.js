/**
 * Formulario de salida de material — autocompletado destinatario/cliente, líneas dinámicas y tipo de salida.
 * Uso interno e incidencia: técnico o atención al cliente. Instalación, nueva instalación y traslado: solo técnico.
 */
(function () {
    let tecnicosData = [];
    let clientsData = [];
    let destinatarioAmplio = false;

    async function loadTecnicos() {
        const url = destinatarioAmplio
            ? '/api/tecnicos-search?categorias=tecnico,atencion_cliente'
            : '/api/tecnicos-search';
        try {
            const r = await fetch(url);
            if (r.ok) tecnicosData = await r.json();
        } catch (e) {
            console.error('Error cargando destinatarios', e);
        }
    }

    async function searchClientsRemote(query) {
        const term = (query || '').trim();
        if (term.length < 2) {
            clientsData = [];
            return [];
        }
        try {
            const r = await fetch('/api/clients-search?movimiento=1&q=' + encodeURIComponent(term));
            clientsData = r.ok ? await r.json() : [];
        } catch (e) {
            console.error('Error buscando clientes', e);
            clientsData = [];
        }
        return clientsData;
    }

    function escapeHtml(value) {
        return String(value ?? '')
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
    }

    function searchItems(data, query, fields) {
        if (!query || query.length < 2) return [];
        const term = query.toLowerCase();
        return data.filter(item =>
            fields.some(f => (item[f] || '').toLowerCase().includes(term))
        ).slice(0, 10);
    }

    function setupAutocomplete(inputId, hiddenId, dropdownId, selectedBoxId, selectedInfoId, clearBtnId, dataLoader, searchFields, renderItem, onSelect, remoteSearch) {
        const input = document.getElementById(inputId);
        const hidden = document.getElementById(hiddenId);
        const dropdown = document.getElementById(dropdownId);
        const selectedBox = document.getElementById(selectedBoxId);
        const selectedInfo = document.getElementById(selectedInfoId);
        const clearBtn = document.getElementById(clearBtnId);
        if (!input || !hidden || !dropdown) return;

        function showResults(results) {
            dropdown.classList.add('app-autocomplete-menu', 'show');
            if (!results.length) {
                dropdown.innerHTML = '<div class="dropdown-item-text text-muted">No se encontraron resultados</div>';
            } else {
                dropdown.innerHTML = results.map(renderItem).join('');
            }
            dropdown.style.display = 'block';
        }

        let remoteTimer = null;

        function runSearch(resetSelection) {
            if (resetSelection) {
                hidden.value = '';
                if (selectedBox) selectedBox.style.display = 'none';
            }
            const query = input.value;
            if (remoteSearch) {
                if (query.trim().length < 2) {
                    dropdown.style.display = 'none';
                    return;
                }
                clearTimeout(remoteTimer);
                remoteTimer = setTimeout(async function () {
                    showResults(await remoteSearch(query));
                }, 250);
                return;
            }
            showResults(searchItems(dataLoader(), query, searchFields));
        }

        input.addEventListener('input', function () {
            runSearch(true);
        });

        input.addEventListener('focus', function () {
            if (input.value.trim().length >= 2) {
                runSearch(false);
            }
        });

        dropdown.addEventListener('click', function (e) {
            const link = e.target.closest('[data-id]');
            if (!link) return;
            e.preventDefault();
            const id = parseInt(link.dataset.id, 10);
            const item = dataLoader().find(x => x.id === id);
            if (!item) return;
            hidden.value = id;
            input.value = item.nom;
            if (selectedInfo) selectedInfo.textContent = onSelect(item);
            if (selectedBox) selectedBox.style.display = 'block';
            dropdown.style.display = 'none';
            dropdown.classList.remove('show');
        });

        document.addEventListener('click', function (e) {
            if (!input.contains(e.target) && !dropdown.contains(e.target)) {
                dropdown.style.display = 'none';
                dropdown.classList.remove('show');
            }
        });

        if (clearBtn) {
            clearBtn.addEventListener('click', function () {
                hidden.value = '';
                input.value = '';
                if (selectedBox) selectedBox.style.display = 'none';
            });
        }
    }

    function setupLineas() {
        const body = document.getElementById('lineasBody');
        const tpl = document.getElementById('lineaRowTemplate');
        const addBtn = document.getElementById('addLineaBtn');
        if (!body || !tpl || !addBtn) return;

        addBtn.addEventListener('click', function () {
            body.appendChild(tpl.content.cloneNode(true));
        });

        body.addEventListener('click', function (e) {
            if (e.target.closest('.btn-remove-linea')) {
                const rows = body.querySelectorAll('.linea-row');
                if (rows.length <= 1) {
                    alert('Debe haber al menos una línea.');
                    return;
                }
                e.target.closest('.linea-row').remove();
            }
        });
    }

    function clearClienteFields() {
        const hidden = document.getElementById('id_client');
        const input = document.getElementById('client_search');
        const selectedBox = document.getElementById('selected_client');
        if (hidden) hidden.value = '';
        if (input) input.value = '';
        if (selectedBox) selectedBox.style.display = 'none';
    }

    function applyTipoSalidaUI(tipoSalida) {
        const clienteCol = document.getElementById('clienteFieldCol');
        const requiredMark = document.querySelector('.cliente-required-mark');
        const optionalMark = document.querySelector('.cliente-optional-mark');
        const hint = document.querySelector('.cliente-hint');
        const isUsoInterno = tipoSalida === 'uso_interno';

        if (clienteCol) {
            clienteCol.style.display = isUsoInterno ? 'none' : '';
        }
        if (requiredMark) requiredMark.style.display = isUsoInterno ? 'none' : 'inline';
        if (optionalMark) optionalMark.style.display = isUsoInterno ? 'none' : 'inline';
        if (hint) hint.style.display = isUsoInterno ? 'none' : 'block';

        if (isUsoInterno) {
            clearClienteFields();
        }
    }

    document.addEventListener('DOMContentLoaded', async function () {
        const form = document.getElementById('salidaForm')
            || document.getElementById('instalacionForm')
            || document.getElementById('trasladoForm');
        const tipoSalida = form ? (form.dataset.tipoSalida || '') : '';
        destinatarioAmplio = tipoSalida === 'uso_interno' || tipoSalida === 'incidencia';

        await loadTecnicos();

        setupAutocomplete(
            'tecnico_search', 'id_tecnico', 'tecnico_dropdown',
            'selected_tecnico', 'selected_tecnico_info', 'clearTecnicoBtn',
            () => tecnicosData,
            ['nom', 'telephone', 'agencia', 'ciudad', 'categoria_label'],
            item => {
                const cat = destinatarioAmplio && item.categoria_label
                    ? ` <span class="badge bg-light text-dark border ms-1">${escapeHtml(item.categoria_label)}</span>`
                    : '';
                return `<a href="#" class="dropdown-item" data-id="${Number(item.id)}">
                <strong>${escapeHtml(item.nom)}</strong>${cat}<br>
                <small class="text-muted"><i class="fas fa-phone me-1"></i>${escapeHtml(item.telephone)} — ${escapeHtml(item.agencia)}</small>
            </a>`;
            },
            item => (destinatarioAmplio && item.categoria_label
                ? `${item.nom} — ${item.telephone} (${item.categoria_label})`
                : `${item.nom} — ${item.telephone}`)
        );

        setupAutocomplete(
            'client_search', 'id_client', 'client_dropdown',
            'selected_client', 'selected_client_info', 'clearClientBtn',
            () => clientsData,
            ['nom', 'telephone', 'ville', 'adresse'],
            item => {
                const badge = item.categoria === 'corporativo'
                    ? '<span class="badge bg-primary ms-1">Corporativo</span>'
                    : '<span class="badge bg-secondary ms-1">Particular</span>';
                return `<a href="#" class="dropdown-item" data-id="${Number(item.id)}">
                    <strong>${escapeHtml(item.nom)}</strong>${badge}<br>
                    <small class="text-muted">${escapeHtml(item.telephone)} — ${escapeHtml(item.ville)}</small>
                </a>`;
            },
            item => item.nom,
            searchClientsRemote
        );

        setupLineas();
        applyTipoSalidaUI(tipoSalida);

        if (form) {
            form.addEventListener('submit', function (e) {
                const tecnicoId = document.getElementById('id_tecnico').value;
                if (!tecnicoId) {
                    e.preventDefault();
                    alert(destinatarioAmplio ? 'Seleccione un destinatario.' : 'Seleccione un técnico.');
                    return;
                }
                if (tipoSalida !== 'uso_interno') {
                    const clientId = document.getElementById('id_client').value;
                    if (!clientId) {
                        e.preventDefault();
                        alert('Seleccione un cliente.');
                    }
                }
            });
        }
    });
})();
