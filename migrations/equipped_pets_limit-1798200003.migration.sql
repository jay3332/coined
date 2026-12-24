-- Unequips the pets of everyone who has more equipped than allowed, keeping those which they have progressed the most.
UPDATE pets SET equipped = FALSE
FROM (
    SELECT
        user_id, pet, ROW_NUMBER() OVER (PARTITION BY user_id ORDER BY evolution DESC, exp DESC, pet) AS position
    FROM pets
    WHERE equipped
) AS ranked, users
WHERE ranked.user_id = pets.user_id
    AND ranked.pet = pets.pet
    AND users.user_id = pets.user_id
    AND ranked.position > users.max_equipped_pets;
